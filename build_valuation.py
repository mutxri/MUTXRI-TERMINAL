#!/usr/bin/env python3
"""build_valuation.py - PRO valuation, estimates and model signal per security.

Reads, for every security on the four boards:
  static_data/market_<EX>.json              dated closing price (the only price used)
  static_data/financials/<T>__income.json   revenue, net profit, EPS
  static_data/financials/<T>__balance.json  equity, borrowings, cash
  static_data/financials/<T>__cashflow.json operating cash flow, capex, dividends
  static_data/analytics/<T>.json            F-score and risk flags (quality)
  static_data/fx.json                       rate to restate statements filed in
                                            another currency into the price's
  features/api/bonds.json                   government yield per country (risk-free)
  pro_data/guidance/<EX>_<T>.json           company guidance, when one is on file

Writes pro_data/valuation/<EX>_<T>.json and pro_data/valuation/index.json.
pro_data/ is NOT part of the static site: the backend serves it to Pro accounts.

Honesty rules this file keeps:
  * Every estimate is labelled as a model estimate with the inputs it stands on.
  * Fair value needs at least two independent models; otherwise NOT RATED.
  * Unit mismatches (EPS vs net profit / shares) and stale prices give NOT RATED,
    with the reason, never a number built on a figure that cannot be checked.
  * Company guidance is only ever quoted from a file that names its page/source.
  * Statements filed in another currency are restated into the price's currency
    at a dated rate from static_data/fx.json, named on the record. No rate on
    file, or one over MAX_FX_AGE_DAYS old, gives NOT RATED and says so; a rate
    is never invented or fetched.
  * A security that cannot be rated still carries everything that does not depend
    on a fair value - its last close, its 6-month trend, its quality score, the
    filing check, the revenue and earnings estimates, the rate any translation
    used, the other lines it shares its accounts with, and what every model found
    and where it stopped - plus "needed": what it would take to rate it. None of
    that is ever a guess: a figure that is not on disk stays absent.
"""
import json, os, re, statistics, sys, time
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.abspath(__file__))
SD = os.path.join(ROOT, "static_data")
OUT = os.path.join(ROOT, "pro_data", "valuation")
GUIDE = os.path.join(ROOT, "pro_data", "guidance")

EXCHANGES = {"NSE": "KE", "NGX": "NG", "JSE": "ZA", "EGX": "EG"}
EQUITY_RISK_PREMIUM = 6.0        # percentage points over the government yield
MAX_PRICE_AGE_DAYS = 10          # an older close is not a price to value against
MAX_FX_AGE_DAYS = 7              # an older translation rate is not used: the statements stay untranslated
TRANSLATABLE = ("USD", "EUR", "GBP")  # reporting currencies a translation is accepted for (see translate_statements)
MODEL_SANE = (0.1, 10.0)         # a model value outside 0.1x..10x the price is a data error
OUTLIER_SPREAD = 3.0             # max/min of the models above which the furthest one is dropped
TREND_DAYS = 182                 # price trend window for the signal's momentum step
MIN_OWN_PE = 3.0                 # below this trailing P/E the earnings are treated as one-off: held for review
MAX_OWN_PE = 60.0                # above this the peer-earnings model is not used (earnings too depressed)
MAX_ROE_FOR_PB = 0.60            # above this the book-value model is not used (equity too thin)
EXTREME_UPSIDE = 1.0            # +/-100%: past this a fair value is shown but not acted on
MIN_SPREAD = 0.03
# A Gordon perpetuity divides by r - g, so the whole answer rests on that gap.
# audit 2026-12-20: because growth was pinned two points under the government
# yield, the gap reduced to the solved equity premium plus two, and nothing
# else. The premium then stopped being a risk premium and became the dial that
# made the book value and dividend models agree with the market: at 1% the
# median NSE security read +27.7% and at 3% it read -2.9%. The earnings
# multiple, which does not depend on the discount rate at all and had Kenyan
# banks on four to six times earnings, was outvoted by two models swinging on
# that dial. A perpetuity needs a real gap to be worth anything, so below this
# one the book value and dividend models decline instead of being stretched.
MIN_PERP_SPREAD = float(os.environ.get("MX_MIN_PERP_SPREAD", "0.05"))
# Five points, because growth here is read off a government yield and is itself
# uncertain by a point or two: at a five point gap a one point error in growth
# moves the value by a fifth, and at three points it moves it by a third.

# Shares are a claim on real output, so the return demanded of them cannot be
# below the rate at which money is losing its value. Nigeria is where this
# bites: an FGN 2033 bond yielding 20.1% against consumer prices rising 23.01%
# is already a real loss before any equity risk is priced, and the solved
# premium of 1.79% on top of it put the Nigerian cost of equity at about minus
# one percent in real terms. No investor holds equity in perpetuity for a
# guaranteed loss of purchasing power, so the premium is not allowed to solve
# below whatever keeps the real cost of equity at this much. It is a floor and
# not a target: on Kenya, South Africa and Egypt the yield already clears
# inflation by a wide margin and this never binds.
MIN_REAL_COST_OF_EQUITY = 3.0               # perpetual growth stays at least 3 points under the discount rate;
                                 # 5 points was tested 2026-11-28 and made BUY calls worse in the backtest
INPUT_CHECKS = {}                # filled by build() from verify_valuation_inputs.py output
FORECAST_YEARS = 3
DCF_YEARS = 5
FINANCIAL_SECTOR = re.compile(r"bank|insur|financ|invest|asset manag|reit|mortgage", re.I)

# The JSE's sector field puts 52 securities in "Financial Services", and 21 of
# them are plainly operating companies: Sea Harvest catches and sells fish,
# Metair makes car batteries, Trellidor makes security gates, Sephaku makes
# cement, Omnia makes fertiliser, Premier mills flour, Stadio runs private
# universities. The word "Investments" or "Holdings" in a company's registered
# name is not a line of business.
#
# The cost of the mislabel is real: dcf() is withheld from a financial because
# free cash flow to the firm means little for one, and these then fall below
# the two-model quorum and go unrated. They are not financials and their cash
# flow is ordinary, so the discounted cash flow is exactly the right model for
# them. Listed by ticker and judged one at a time on what the company does;
# the genuinely financial half of that bucket is left alone, investment
# holdings, insurers, the exchange and the property funds included.
# static_data/financials is keyed by bare ticker with no exchange in front, so
# two exchanges that use the same code share one file. Only two collide out of
# 899, and in both the file belongs to the other listing:
#   JSE:BAT is Brait PLC, and BAT__income.json is BAT Kenya's (batkenya.com)
#   JSE:UPL is Universal Partners, and UPL__income.json is University Press
#           Plc of Lagos's (doclib.ngxgroup.com)
# Neither rates today, because the statements are in KES and NGN against a ZAR
# price and translation is limited to USD, EUR and GBP. But the trailing P/E is
# taken in build()'s first pass with no currency test, so University Press's
# earnings over Universal Partners' price, 36.5, has been sitting in the JSE
# Real Estate peer median: another company's figure setting a multiple that
# values real securities. The right repair is an exchange prefix on the
# financials key, which is a wider change than this file. Until then these two
# read no statements at all, which is the truth: none are on file for them.
WRONG_COMPANY_FILE = {("JSE", "BAT"), ("JSE", "UPL")}

NOT_FINANCIAL = {
    "JSE": {
        "4SI": "information technology services",
        "ADR": "staffing and human resources services",
        "BVT": "diversified industrial and services group",
        "CAA": "consumer goods distribution",
        "CCC": "pharmaceuticals",
        "CGR": "residential property development and construction",
        "DNB": "manufacturing, textiles and branded goods",
        "MTA": "automotive batteries and components",
        "NVS": "commercial printing and media",
        "NWL": "consumer electronics and appliances",
        "OMN": "chemicals and fertiliser",
        "PBT": "information technology services",
        "PMR": "milling, baking and packaged food",
        "SDO": "private tertiary education",
        "SEB": "software",
        "SEP": "cement",
        "SHG": "fishing and seafood",
        "SOH": "electrical cable manufacturing",
        "SSK": "civil engineering and construction",
        "TRL": "security barrier manufacturing",
        "VIS": "property development",
    },
}

# Residual income (abnormal earnings / Edwards-Bell-Ohlson), for the financials
# whose free cash flow model is excluded. See rim_model() for the assumptions.
#
# OFF by default, and it must stay off until a backtest says otherwise. Run it
# with MX_RIM=1 to measure it again; nothing published reads it as it stands.
#
# Backtest 2026-12-19 (rim_backtest, five formation dates 2023-06-30, 2024-06-28,
# 2024-12-31, 2025-06-30, 2025-11-27, each against the next 12 months of price
# return measured off the median of the security's own exchange):
#   * 106 securities were rated that would otherwise have been NOT RATED.
#     Median excess return -15.8%, 36% beat their market.
#   * Signal direction was right 38 times out of 87 actionable calls: 44%, worse
#     than a coin toss. The 32 ACCUMULATE calls it created were right 6 times
#     (19%), median excess return -21.6%.
#   * The rank correlation between this model's own upside and the next year's
#     excess return is -0.15, and for the fair value it feeds, -0.08. Both have
#     the WRONG SIGN: the cheaper it called a financial, the worse that security
#     then did.
#   * Of 37 securities already rated whose signal it moved, the move was right
#     10 times and wrong 23.
# Only the bearish half holds up at all (SELL right 16/26, SHORT 16/29), and
# cutting the model down to that on a sample this size would be fitting noise.
# The theory is sound and the implementation below is faithful to it; the
# evidence on these four boards does not support charging anyone for it.
RIM_ENABLED = os.environ.get("MX_RIM") == "1"
RIM_YEARS = 10                   # abnormal returns fade to nothing over ten years
RIM_PERSISTENCE = 0.62           # each year's abnormal return keeps 62% of the last one's
RIM_MIN_YEARS = 3                # years of overlapping positive equity and net profit required
RIM_MAX_ROE = 0.40               # a median ROE above this is not a return a lender can hold
RIM_MAX_ROE_SD = 0.25            # 25 points of year-to-year ROE scatter: too erratic to stand for one rate
RIM_PB_BOUND = (0.20, 3.00)      # the implied price to book a residual income model may print

# Signal bands on upside = fair value / price - 1
BANDS = [(0.40, "BUY"), (0.15, "ACCUMULATE"), (-0.15, "HOLD"), (-0.40, "SELL")]
LADDER = ["SHORT", "SELL", "HOLD", "ACCUMULATE", "BUY"]


def load(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def risk_free():
    """Longest-tenor government yield per country, with its date and name."""
    out = {}
    d = load(os.path.join(ROOT, "features", "api", "bonds.json")) or {}
    for c in d.get("countries", []):
        best = None
        for ins in c.get("instruments", []):
            y = ins.get("yield")
            if not isinstance(y, (int, float)):
                continue
            t = ins.get("tenor", "")
            m = re.match(r"(\d+)\s*([dmy])", t)
            days = int(m.group(1)) * {"d": 1, "m": 30, "y": 365}[m.group(2)] if m else 0
            if best is None or days > best[0]:
                best = (days, ins)
        if best:
            out[c["iso"]] = {"yield": best[1]["yield"], "name": best[1]["name"],
                             "as_of": best[1].get("as_of"), "source": c.get("source")}
    return out


def inflation():
    """Latest published consumer price inflation per country.

    static_data/macro.json carries the World Bank series (FP.CPI.TOTL.ZG) for
    all four countries, which is a published figure rather than an estimate of
    ours, and it is what the real cost of equity is measured against."""
    out = {}
    d = load(os.path.join(SD, "macro.json")) or {}
    for c in d.get("countries", []):
        v, iso = c.get("inflation"), c.get("iso2")
        if isinstance(v, (int, float)) and iso:
            out[iso] = {"pct": v, "year": c.get("inflation_year"),
                        "name": d.get("indicator_name"), "source": d.get("source"),
                        "source_url": d.get("source_url")}
    return out


# ---------------------------------------------------------------- statements
def rows_by_label(d):
    return {(r.get("label") or "").strip(): r.get("values") or [] for r in (d or {}).get("rows", [])}


def pick(rows, *names, regex=None):
    for n in names:
        if n in rows:
            return rows[n]
    if regex:
        rx = re.compile(regex, re.I)
        for k, v in rows.items():
            if rx.search(k):
                return v
    return None


def series(periods, vals):
    """{period: value} for numeric cells only."""
    out = {}
    for p, v in zip(periods or [], vals or []):
        if isinstance(v, (int, float)):
            out[p] = float(v)
    return out


def fy(p):
    m = re.match(r"FY(\d{4})$", p or "")
    return int(m.group(1)) if m else None


_DLC = None


def dlc_groups():
    """Statements that appear under more than one ticker, keyed by ticker.

    A dual listed company keeps one set of group accounts behind two listed
    lines, and files the same figures under both. Ninety One is the case that
    forced this: NY1 and N91 both carry revenue 763.3m, net profit 153.5m and
    EPS 0.171, against share counts of 327.0m and 625.5m. The printed EPS is
    struck on the two lines together, about 897m shares, so dividing group
    profit, equity or cash flow by either line on its own overstates every per
    share figure, by 2.9x for NY1 and 1.5x for N91. That is how a 32.50 share
    came to carry a fair value of 190.77.

    The earnings multiple is unharmed, since it reads the printed EPS, which is
    already on the right base. It is the book value and cash flow models that
    break, and the outlier rule then drops the sound multiple as the one
    furthest from the median of the two broken ones.

    Returns {ticker: (fingerprint, [(ticker, shares), ...])} for the groups
    where the figures match but the share counts do not.
    """
    global _DLC
    if _DLC is not None:
        return _DLC
    seen = {}
    try:
        names = os.listdir(os.path.join(SD, "financials"))
    except OSError:
        names = []
    for fn in names:
        if not fn.endswith("__income.json") or fn.startswith("_backup"):
            continue
        r = load(os.path.join(SD, "financials", fn)) or {}
        rows = r.get("rows")
        if not isinstance(rows, list):
            continue
        key = []
        for row in rows:
            lab = str(row.get("label") or "").strip().lower()
            if lab in ("revenue", "net profit", "profit before tax"):
                key.append((lab, tuple(row.get("values") or ())))
        sh = r.get("sharesOutstanding")
        if len(key) < 2 or not sh:
            continue
        seen.setdefault((r.get("currency"), tuple(sorted(key))), []).append(
            (fn[:-len("__income.json")], float(sh)))
    _DLC = {}
    for fp, members in seen.items():
        if len(members) < 2:
            continue
        if len({sh for _, sh in members}) < 2:
            continue      # same figures AND same count: not this problem
        for tk, _ in members:
            _DLC[tk] = (fp, sorted(members))
    return _DLC


def statements(ticker):
    base = os.path.join(SD, "financials", ticker + "__%s.json")
    inc, bal, cfs = (load(base % s) for s in ("income", "balance", "cashflow"))
    # A file tagged "interim" (its newest column is a quarter) still carries full-year
    # FY columns; only those are ever read (ordered() keeps FY labels alone), so the
    # company is valued on them instead of being dropped (audit 2026-11-28).
    if not inc or not inc.get("rows") or not any(fy(p) for p in inc.get("periods") or []):
        return None
    ri, rb, rc = rows_by_label(inc), rows_by_label(bal), rows_by_label(cfs)
    pi = inc.get("periods") or []
    pb = (bal or {}).get("periods") or []
    pc = (cfs or {}).get("periods") or []

    debt = {}
    for lab in ("Borrowings (Current)", "Borrowings (Non-Current)", "Borrowings", "Borrowed Funds"):
        for p, v in series(pb, rb.get(lab)).items():
            debt[p] = debt.get(p, 0.0) + v

    # Dividends are sometimes filed under two labels in different years (Stanbic
    # Kenya: "Dividends Paid" for FY2025, "Dividends paid to Owners of the Company"
    # for FY2024, zero in the other's year). Every dividends-paid row is merged and
    # each year takes the largest amount any of them carries.
    divmerge = {}
    for lab, vals in rc.items():
        if re.match(r"(?i)^dividends? paid", lab):
            for p, v in series(pc, vals).items():
                divmerge[p] = max(divmerge.get(p, 0.0), abs(v))
    div = [divmerge.get(p) for p in pc] if divmerge else None
    shares = inc.get("sharesOutstanding") or (bal or {}).get("sharesOutstanding")
    dlc = dlc_groups().get(ticker)
    shares_basis = "as filed"
    if not shares:
        # Implied from the issuer's own figures: net profit / printed EPS, newest
        # year where both are positive. Labelled, so the reader knows it is derived.
        npf = series(pi, pick(ri, "Net Profit", "Total Profit/Loss"))
        eps = series(pi, pick(ri, "EPS", "Earnings Per Share", "Basic and Diluted Earnings Per Share (KShs)"))
        both = sorted((fy(p), npf[p] / eps[p]) for p in npf if p in eps and fy(p) and npf[p] > 0 and eps[p] > 0)
        if both:
            shares = both[-1][1]
            shares_basis = "implied: FY%d net profit / EPS" % both[-1][0]
    return {
        "currency": inc.get("currency"),
        "shares_basis": shares_basis,
        "dlc": dlc[1] if dlc else None,
        "shares": shares,
        "source_url": inc.get("source_url"),
        "revenue": series(pi, pick(ri, "Revenue", "Insurance Revenue", "Revenue From Contracts With Customers")),
        "net_profit": series(pi, pick(ri, "Net Profit", "Total Profit/Loss")),
        "eps": series(pi, pick(ri, "EPS", "Earnings Per Share", "Basic and Diluted Earnings Per Share (KShs)")),
        "ebit": series(pi, pick(ri, "Operating Profit (EBIT)", "Operating Profit")),
        "pbt": series(pi, pick(ri, "Profit Before Tax", "Profit Before Income Tax")),
        "equity": series(pb, pick(rb, "Total Equity", "Total equity", "Total Shareholders' Funds",
                                  "Total Shareholders' Equity", "Equity Attributable to Owners of the Company")),
        "cash": series(pb, pick(rb, "Cash And Cash Equivalents", "Cash and Cash Equivalents",
                                "Cash and bank balances", "Cash and Bank Balances")),
        "debt": debt,
        "ocf": series(pc, pick(rc, "Operating Cash Flow")),
        "capex": series(pc, pick(rc, "Capital Expenditure")),
        "fcf": series(pc, pick(rc, "Free Cash Flow")),
        "dividends": {p: abs(v) for p, v in series(pc, div).items()} if div else {},
    }


SERIES = ("revenue", "net_profit", "eps", "ebit", "pbt", "equity", "cash", "debt", "ocf", "capex", "fcf", "dividends")


def price_currency(s):
    """The currency a quoted price is in once the cents factor is taken off:
    the JSE quotes in cents ("ZAc"), and 7713100c is 771.31 ZAR, not 771.31c."""
    return "ZAR" if (s.get("currency") or "").lower() == "zac" else (s.get("currency") or "")


# ------------------------------------------------------- currency translation
# Fifty-three JSE securities file their statements in USD, GBP or EUR while the
# share is quoted in ZAR cents - Anglo American, British American Tobacco and
# Richemont among them. They used to be NOT RATED on the currency alone. The
# statements are now restated into the currency the share is priced in, at the
# rate static_data/fx.json holds, and the rate is written onto the record.
_FX = None


def fx_matrix():
    """{(base, to): (rate, as_of, kind)} from static_data/fx.json.

    A cell's rate is units of `to` per ONE unit of `base`: the file carries
    base USD -> to ZAR = 17.72, which is the right way round for USD/ZAR. So a
    figure filed in USD is MULTIPLIED by it to become ZAR.
    """
    global _FX
    if _FX is None:
        _FX = {}
        for row in (load(os.path.join(SD, "fx.json")) or {}).get("matrix") or []:
            base = (row.get("base") or "").upper()
            if not base:
                continue
            for cell in row.get("cells") or []:
                to, rate = (cell.get("to") or "").upper(), cell.get("rate")
                if to and isinstance(rate, (int, float)) and rate > 0:
                    _FX[(base, to)] = (float(rate), row.get("as_of"), row.get("kind"))
    return _FX


def fx_age_days(as_of):
    try:
        return (date.today() - datetime.fromisoformat(str(as_of).replace("Z", "+00:00")).date()).days
    except (TypeError, ValueError):
        return None


def translate_statements(st, to_ccy):
    """The statements restated into the currency the share is priced in.

    Every figure in SERIES is an amount of money, EPS included, so one rate
    multiplies all of them; `shares` is a count and is left exactly as filed.
    (`shares_basis` can be "net profit / EPS", a ratio of two figures in the
    same currency, so the count it implied is unaffected either way.)

    Nothing is ever estimated. Without a rate on file, or on a rate older than
    MAX_FX_AGE_DAYS, the statements come back carrying "fx_error" and the
    security stays NOT RATED with that reason. This is fx.json's own
    convention: "Currencies without a source rate show blank cells rather than
    an estimate." Four JSE securities report in AUD (Aveng, Europa Metals,
    Orion Minerals, Sable Resources) and the file holds no AUD rate, so they
    keep an honest refusal naming the rate that is missing.

    A translation is only accepted from USD, EUR or GBP. The other mismatched
    reporting currencies on the JSE board are not a currency problem but the
    wrong company: JSE:BAT is Brait PLC and its income file is BAT Kenya's,
    JSE:UPL is Universal Partners and its file is University Press Plc of
    Lagos. Translating those would put a confident number on a filing that
    belongs to someone else, so they stay unrated. Oando (JSE:OAO, NGN) is a
    genuine cross-listing and is held back with them until its file is checked.

    A currency tag that is simply wrong is caught downstream rather than here.
    Investec Limited (JSE:INL) files in rands and its income file is tagged GBP;
    translating it multiplies every figure by 22.6, which leaves a trailing P/E
    of 0.6 and models 20x the price, so MIN_OWN_PE and MODEL_SANE both refuse
    it. The security stays NOT RATED either way; the reason text is the one that
    changes. The tag itself belongs in the financials file, not in this script.
    """
    frm, to = (st.get("currency") or "").upper(), (to_ccy or "").upper()
    if not frm or not to or frm == to:
        return st
    held = fx_matrix().get((frm, to))
    if frm not in TRANSLATABLE:
        if held is None:
            why = ("statements are in %s but the price is in %s, and no %s/%s rate is on file to translate "
                   "them (static_data/fx.json carries no %s rate)" % (frm, to, frm, to, frm))
        else:
            why = ("statements are in %s but the price is in %s; a rate between the two is on file, but a "
                   "translation is only made from a major reporting currency, so this one is held until a "
                   "person has confirmed the filing belongs to this company" % (frm, to))
        return dict(st, fx_error=why)
    if held is None:
        return dict(st, fx_error="statements are in %s but the price is in %s, and no %s/%s rate is on file to "
                                 "translate them (static_data/fx.json)" % (frm, to, frm, to))
    rate, as_of, kind = held
    age = fx_age_days(as_of)
    if age is None or age > MAX_FX_AGE_DAYS:
        return dict(st, fx_error="statements are in %s but the price is in %s, and the %s/%s rate on file %s, "
                                 "so it is not used to restate a set of statements"
                                 % (frm, to, frm, to,
                                    "carries no date" if age is None else
                                    "is %d days old, past the %d-day limit" % (age, MAX_FX_AGE_DAYS)))
    out = dict(st)
    for k in SERIES:
        out[k] = {p: v * rate for p, v in (st.get(k) or {}).items()}
    out["currency"] = to
    out["fx"] = {
        "from": frm, "to": to, "rate": rate,
        "direction": "%s per 1 %s" % (to, frm),
        "as_of": as_of, "age_days": age, "kind": kind or "spot",
        "applied_to": "every figure in the statements, earnings per share included; "
                      "the share count is as filed and is not translated",
        "basis": "Spot rate on the date above, not the average rate for each reporting year. IAS 21 would "
                 "translate income at the average rate for the period and the balance sheet at the closing "
                 "rate; a single spot rate is an approximation, and it moves the whole statement by the same "
                 "factor, so ratios (margin, return on equity, the earnings multiple) are unchanged by it.",
        "source": "static_data/fx.json",
    }
    return out


def as_known_at(st, max_fy):
    """The statements as they stood when FY<max_fy> was the newest published year:
    later years are dropped, so a backtest never sees a figure from its future."""
    if not st or max_fy is None:
        return st
    st = dict(st)
    for k in SERIES:
        st[k] = {p: v for p, v in st[k].items() if fy(p) and fy(p) <= max_fy}
    return st


def ordered(s):
    """[(year, value)] oldest first, annual FY labels only."""
    return sorted(((fy(p), v) for p, v in s.items() if fy(p)), key=lambda t: t[0])


def contiguous(pairs):
    """Longest run of consecutive years ending at the newest one."""
    if not pairs:
        return []
    run = [pairs[-1]]
    for y, v in reversed(pairs[:-1]):
        if y == run[0][0] - 1:
            run.insert(0, (y, v))
        else:
            break
    return run


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def r2(x, n=2):
    return None if x is None else round(x, n)


# ------------------------------------------------------------------ models
def estimates(st, g_lt, guidance):
    rev = contiguous(ordered(st["revenue"]))
    npf = dict(ordered(st["net_profit"]))
    if len(rev) < 3:
        return None, "fewer than three consecutive years of revenue"
    growth = [rev[i][1] / rev[i - 1][1] - 1 for i in range(1, len(rev)) if rev[i - 1][1] > 0]
    if len(growth) < 2:
        return None, "revenue history cannot be turned into growth rates"
    years = rev[-1][0] - rev[0][0]
    cagr = (rev[-1][1] / rev[0][1]) ** (1 / years) - 1 if rev[0][1] > 0 and rev[-1][1] > 0 else statistics.mean(growth)
    g0 = clamp(cagr, -0.15, 0.30)
    spread = statistics.pstdev(growth) if len(growth) > 1 else 0.05
    spread = clamp(spread, 0.02, 0.15)
    margins = [npf[y] / v for y, v in rev[-3:] if y in npf and v]
    if not margins:
        return None, "no net profit for the revenue years"
    # Recency-weighted (newest 3, then 2, then 1): a plain median of three years
    # dragged a company whose margin had just stepped up straight back down,
    # forecasting an earnings fall nothing in the statements points to.
    w = [1, 2, 3][-len(margins):]
    margin = sum(m * k for m, k in zip(margins, w)) / sum(w)
    # One set of group accounts behind more than one listed line means this
    # line's share count is NOT the base the group's earnings per share is
    # struck on, so a forecast EPS divided by it would be overstated by the
    # very factor the dual-listing guard exists to refuse (Ninety One: 2.9x on
    # NY1). The revenue and net profit forecasts are group figures and need no
    # denominator, so they stand; the per-share line is left out instead of
    # being printed wrong.
    shares = None if st.get("dlc") else st["shares"]

    # Company-guided growth replaces the model for the first forecast year only
    # when the guidance was published with or after the newest reported year;
    # guidance from an older document describes a year that is already reported.
    guided_g, guide_note = None, None
    if guidance and isinstance(guidance.get("revenue_growth_pct"), (int, float)):
        gy = (guidance.get("revenue_growth_basis") or {}).get("doc_year")
        if gy and gy >= rev[-1][0]:
            guided_g = guidance["revenue_growth_pct"] / 100.0
        else:
            guide_note = "company revenue guidance on file is from %s, before the latest reported year FY%d, so the model is used" % (gy, rev[-1][0])

    rows = []
    last_y, last_rev = rev[-1]
    cur = {"low": last_rev, "base": last_rev, "high": last_rev}
    for k in range(1, FORECAST_YEARS + 1):
        fade = k / DCF_YEARS
        gb = g0 + (g_lt - g0) * fade
        if k == 1 and guided_g is not None:
            gb = guided_g
        gl = gb - spread
        gh = gb + spread
        cur = {"low": cur["low"] * (1 + gl), "base": cur["base"] * (1 + gb), "high": cur["high"] * (1 + gh)}
        npb = cur["base"] * margin
        rows.append({
            "period": "FY%dE" % (last_y + k),
            "revenue": {kk: round(v) for kk, v in cur.items()},
            "revenue_growth_pct": r2(gb * 100, 1),
            "net_profit": round(npb),
            "eps": r2(npb / shares, 3) if shares else None,
            "basis": "company guidance" if (k == 1 and guided_g is not None) else "model",
        })
    hist = [{"period": "FY%d" % y, "revenue": round(v), "net_profit": round(npf[y]) if y in npf else None}
            for y, v in rev]
    return {
        "history": hist,
        "forecast": rows,
        "assumptions": {
            # The statements' own currency. It is not always the one the share
            # trades in (AngloGold reports in USD and trades in ZAR), so the
            # reader is told which currency these figures are in.
            "currency": st.get("currency"),
            "revenue_cagr_pct": r2(cagr * 100, 2),
            "cagr_window": "FY%d to FY%d" % (rev[0][0], rev[-1][0]),
            "start_growth_pct": r2(g0 * 100, 2),
            "long_run_growth_pct": r2(g_lt * 100, 2),
            "range_pct": r2(spread * 100, 2),
            "net_margin_pct": r2(margin * 100, 2),
            "margin_window": "last %d years, newest weighted most" % len(margins),
            "eps_basis": None if shares else (
                "no earnings per share: these accounts are filed under more than one listed line and this "
                "line's share count is not the base the group's own earnings per share is struck on"
                if st.get("dlc") else
                "no earnings per share: the number of shares in issue is not on file"),
            "guidance_used": guided_g is not None,
            "guidance_note": guide_note,
            "method": "Growth starts at the historical CAGR and fades in a straight line to the "
                      "long-run rate over %d years; low/high move the path by one standard deviation "
                      "of past yearly growth; net profit is revenue times the weighted net margin." % DCF_YEARS,
        },
    }, None


def dcf(st, r, g_lt, est):
    fcf = ordered(st["fcf"]) or []
    if not fcf:
        ocf, cap = dict(ordered(st["ocf"])), dict(ordered(st["capex"]))
        fcf = [(y, ocf[y] + cap[y]) for y in sorted(ocf) if y in cap]
    last3 = [v for _, v in fcf[-3:]]
    if len(last3) < 2:
        return None, "fewer than two years of free cash flow"
    base = statistics.median(last3)
    if base <= 0:
        return None, "median free cash flow is not positive"
    path = [f["revenue_growth_pct"] / 100 for f in est["forecast"]]
    while len(path) < DCF_YEARS:
        path.append(g_lt)
    tg = min(g_lt, r - MIN_SPREAD)
    pv, cf = 0.0, base
    for i, g in enumerate(path, start=1):
        cf *= (1 + g)
        pv += cf / (1 + r) ** i
    tv = cf * (1 + tg) / (r - tg)
    pv += tv / (1 + r) ** DCF_YEARS
    return {"value": pv / st["shares"], "inputs": "median FCF of last %d years %s; %d-year growth path from the "
            "estimates, terminal growth %.1f%%, discount rate %.1f%%" % (len(last3), fmt_big(base), DCF_YEARS, tg * 100, r * 100)}, None


def one_off_earnings(st):
    """A reason string when the newest year's net profit sits materially above its
    pre-tax or operating profit, else None."""
    npf = dict(ordered(st["net_profit"]))
    if not npf:
        return None
    y = max(npf)
    n = npf[y]
    if n <= 0:
        return None
    pbt = dict(ordered(st.get("pbt") or {})).get(y)
    ebit = dict(ordered(st.get("ebit") or {})).get(y)
    # 10% headroom allows an ordinary tax credit; a pre-tax loss always trips it
    if pbt is not None and n > pbt * 1.10:
        return ("FY%d net profit %s is above profit before tax %s: the year includes gains outside the "
                "operating business (a disposal or discontinued operations) that do not repeat"
                % (y, fmt_big(n), fmt_big(pbt)))
    # Net profit above OPERATING profit is not tested: in high-rate markets a
    # cash-rich company's interest income is recurring, and for insurers investment
    # income is the business (checked 2026-11-28: IFAP, NINH, INTENEGINS).
    return None


def pe_model(st, peer_pe, peer_basis, own_pe=None):
    eps = ordered(st["eps"])
    if not eps or eps[-1][1] <= 0:
        return None, "latest EPS is not positive"
    if not peer_pe:
        return None, "no peer earnings multiple"
    if own_pe is not None and own_pe > MAX_OWN_PE:
        return None, ("own P/E %.0f is far above any peer: earnings are too depressed to value on a multiple"
                      % own_pe)
    return {"value": eps[-1][1] * peer_pe,
            "inputs": "FY%d EPS %.3f x %s P/E %.1f" % (eps[-1][0], eps[-1][1], peer_basis, peer_pe)}, None


def pb_model(st, r, g_lt):
    eq = dict(ordered(st["equity"]))
    npf = dict(ordered(st["net_profit"]))
    yrs = [y for y in sorted(eq) if y in npf and eq[y] > 0][-3:]
    if len(yrs) < 2:
        return None, "fewer than two years of equity and profit"
    roe = statistics.median(npf[y] / eq[y] for y in yrs)
    if roe > MAX_ROE_FOR_PB:
        # audit 2026-11-28: ROE of 86-187% (Nestle Nigeria, MTN Nigeria, Quickmart)
        # means a sliver of equity, and the justified P/B multiple then explodes
        return None, "return on equity %.0f%% means equity is too small a base for a book-value model" % (roe * 100)
    g = min(g_lt, r - MIN_SPREAD)
    if r - g < MIN_PERP_SPREAD:
        return None, ("the discount rate %.1f%% stands only %.2f points above long run growth %.1f%%: a "
                      "book value multiple of (ROE - g) / (r - g) is division by almost nothing at that gap, "
                      "so it is not a value this market's own rates can support"
                      % (r * 100, (r - g) * 100, g * 100))
    if roe <= g:
        return None, "return on equity %.1f%% does not exceed growth" % (roe * 100)
    bvps = eq[yrs[-1]] / st["shares"]
    mult = (roe - g) / (r - g)
    return {"value": bvps * mult, "inputs": "FY%d book value/share %.2f x justified P/B %.2f (ROE %.1f%%, "
            "growth %.1f%%, discount %.1f%%)" % (yrs[-1], bvps, mult, roe * 100, g * 100, r * 100)}, None


def rim_model(st, r):
    """Residual income (abnormal earnings, Edwards-Bell-Ohlson) for a financial.

    V0 = B0 + sum over t of (ROE - r) x B0 x w^(t-1) / (1+r)^t

    Why this model is here at all: free cash flow to the firm is not a meaningful
    figure for a bank or an insurer - deposits and claims reserves are the raw
    material of the business, not its financing - so dcf() is excluded for them,
    and 61 financials across the four boards then had only one model left and
    went out NOT RATED. Book equity and return on equity ARE meaningful for a
    financial, and this model works from nothing else.

    What it assumes, stated so a reader can disagree with each one:

    * ROE is the MEDIAN of the last RIM_MIN_YEARS..5 reported years, computed on
      average equity where the prior year is on file. A median, because one
      disposal year must not set the rate for the next decade.
    * The abnormal return (ROE - r) decays geometrically at RIM_PERSISTENCE a
      year and stops dead at RIM_YEARS. 0.62 is Dechow, Hutton and Sloan's (1999)
      estimate of the persistence of residual income, and it is the conservative
      end of the range: banking franchises in these markets face rate cycles and
      new entrants, and nothing on file supports a longer-lived advantage. After
      ten years 0.62^10 leaves 0.8% of the first year's abnormal return, so the
      cut-off costs almost nothing.
    * There is NO terminal value and NO book growth. Retained earnings would
      compound the book an ROE above r is earned on; leaving them out understates
      the value of a genuinely good bank and is the side to err on. It also means
      the model carries no growth term, so the MIN_SPREAD condition between the
      discount rate and perpetual growth holds by construction (g = 0 < r).

    A bank earning less than its cost of equity is correctly valued BELOW book
    here. That is the point of the model, and it is why pb_model's refusal when
    ROE does not exceed the long-run growth rate (50 of those 61 securities) is
    not a hole this model has to inherit.

    None of which earned it a place in the published signal: see RIM_ENABLED for
    what the backtest said. It runs only when MX_RIM=1.
    """
    eq = dict(ordered(st["equity"]))
    npf = dict(ordered(st["net_profit"]))
    yrs = [y for y in sorted(eq) if y in npf and eq[y] > 0][-5:]
    if len(yrs) < RIM_MIN_YEARS:
        return None, ("fewer than %d years of equity and profit: too thin for a residual income model"
                      % RIM_MIN_YEARS)
    roes = []
    for y in yrs:
        base = (eq[y] + eq[y - 1]) / 2 if eq.get(y - 1, 0) > 0 else eq[y]
        roes.append(npf[y] / base)
    roe = statistics.median(roes)
    if roe <= 0:
        return None, "median return on equity is not positive over the %d years on file" % len(yrs)
    if roe > RIM_MAX_ROE:
        return None, ("median return on equity %.0f%% is above any rate a deposit-funded business holds: "
                      "the equity base or the profit is not what it appears" % (roe * 100))
    sd = statistics.pstdev(roes)
    if sd > RIM_MAX_ROE_SD:
        return None, ("return on equity swings by %.0f points year to year (%s): too erratic for one "
                      "sustainable rate" % (sd * 100, ", ".join("%.0f%%" % (v * 100) for v in roes)))
    if r <= MIN_SPREAD:
        return None, "discount rate %.1f%% is too low to discount a residual income stream" % (r * 100)
    bvps = eq[yrs[-1]] / st["shares"]
    if bvps <= 0:
        return None, "book value per share is not positive"
    mult = sum(RIM_PERSISTENCE ** (t - 1) / (1 + r) ** t for t in range(1, RIM_YEARS + 1))
    pb = 1 + (roe - r) * mult
    if not (RIM_PB_BOUND[0] <= pb <= RIM_PB_BOUND[1]):
        return None, ("implied price to book %.2f falls outside %.2f to %.2f, the range a residual income "
                      "model can be trusted in" % (pb, RIM_PB_BOUND[0], RIM_PB_BOUND[1]))
    return {"value": bvps * pb,
            "inputs": "FY%d book value/share %.2f x implied P/B %.2f; return on equity %.1f%% (median of "
                      "FY%d-FY%d on average equity), discount rate %.1f%%, abnormal return fading %.0f%% a "
                      "year to nothing over %d years, no terminal value and no book growth"
                      % (yrs[-1], bvps, pb, roe * 100, yrs[0], yrs[-1], r * 100,
                         (1 - RIM_PERSISTENCE) * 100, RIM_YEARS)}, None


_DIV_EVENTS = None


def declared_dps(ex, ticker):
    """[(year, dividend per share)] as the issuer announced it, oldest first.

    The cash statement is the first source for dividends, but 41 of the NSE's 69
    cashflow files carry no dividends-paid row at all, Equity and BAT among them,
    and both plainly pay. Without this the dividend model ran for 14 securities
    out of 898. static_data/dividend_events.json holds the amount per share from
    the issuer's own exchange announcements, which is also the figure the model
    wants: no dividing a cash total by a share count to get back to it.

    Only the NSE file exists today. The other three boards keep the cash route
    until they have one, and say so rather than quietly valuing on nothing.

    A series the source itself marks doubtful is not used.
    """
    global _DIV_EVENTS
    if ex != "NSE":
        return []
    if _DIV_EVENTS is None:
        _DIV_EVENTS = ((load(os.path.join(SD, "dividend_events.json")) or {}).get("data") or {})
    e = _DIV_EVENTS.get(ticker) or {}
    if e.get("doubtful"):
        return []
    out = []
    for a in e.get("annual") or []:
        try:
            y = int(str(a.get("year"))[:4])
        except (TypeError, ValueError):
            continue
        v = a.get("paid")
        if isinstance(v, (int, float)) and v > 0:
            out.append((y, float(v)))
    return sorted(out)


def dividend_funding(st, dps):
    """Return on equity, and what share of earnings the dividend takes.

    A perpetual growth model pays for its growth out of what the company keeps.
    The ceiling is therefore return on equity times the retained share, the
    sustainable growth rate, and a dividend bigger than earnings retains
    nothing at all."""
    eq = dict(ordered(st["equity"]))
    npf = dict(ordered(st["net_profit"]))
    yrs = [y for y in sorted(eq) if y in npf and eq[y] > 0][-3:]
    if len(yrs) < 2 or not st.get("shares"):
        return None, None, None
    roe = statistics.median(npf[y] / eq[y] for y in yrs)
    # Earnings are often filed a year ahead of equity. Judge the dividend against
    # the newest profit actually on file, not against whichever year happens to
    # have a balance sheet beside it: on Williamson Tea those were different
    # years, and the older one was a loss.
    ey = max(npf)
    eps = npf[ey] / st["shares"]
    if not dps:
        return roe, None, ey
    if eps <= 0:
        return roe, float("inf"), ey      # a dividend paid out of a loss funds nothing
    return roe, dps / eps, ey


def ddm_growth(st, r, g_lt, dps):
    """The growth a dividend can actually sustain, or a refusal.

    audit 2026-12-20: nothing here tested whether the dividend could be paid out
    of earnings, let alone grown. Four NSE securities were being valued on a
    dividend larger than their whole profit, compounding at seven percent for
    ever: Williamson Tea paying two and a half times earnings, BAT Kenya a
    third more than earnings and carrying a fair value of 1,055 against a
    market of 485. The arithmetic is unforgiving because the denominator is
    r - g, so a few points of unearned growth multiply the answer rather than
    nudging it."""
    roe, payout, y = dividend_funding(st, dps)
    if r - min(g_lt, r - MIN_SPREAD) < MIN_PERP_SPREAD:
        return None, None, (
            "the discount rate %.1f%% stands only %.2f points above long run growth %.1f%%, and a dividend "
            "discounted across a gap that small is division by almost nothing, so it is not a value this "
            "market's own rates can support"
            % (r * 100, (r - min(g_lt, r - MIN_SPREAD)) * 100, min(g_lt, r - MIN_SPREAD) * 100))
    cap = r - MIN_SPREAD
    if payout is None:
        return min(g_lt, cap), None, None
    if payout == float("inf"):
        return None, payout, (
            "the company lost money in FY%d and paid %.3f a share anyway; a perpetual growth "
            "model funds its growth out of retained earnings, and a dividend paid out of a "
            "loss retains nothing, so the model does not apply to this security" % (y, dps))
    if payout >= 1.0:
        return None, payout, (
            "the dividend of %.3f a share is %.0f%% of FY%d earnings per share; a perpetual "
            "growth model funds its growth out of what is retained, and nothing is being "
            "retained here, so the model does not apply to this security"
            % (dps, payout * 100, y))
    sgr = roe * (1.0 - payout) if roe is not None else None
    g = min(g_lt, cap)
    if sgr is not None and sgr < g:
        return sgr, payout, None
    return g, payout, None


def ddm(st, r, g_lt, declared=()):
    all_years = ordered(st["dividends"])
    d = [(y, v) for y, v in all_years if v > 0]
    # the newest year on file must itself carry a dividend, and at least two years must
    if len(d) >= 2 and all_years and all_years[-1][1] > 0:
        dps = d[-1][1] / st["shares"]
        g, payout, refuse = ddm_growth(st, r, g_lt, dps)
        if refuse:
            return None, refuse
        return {"value": dps * (1 + g) / (r - g), "inputs": "dividends paid in cash during FY%d, %.3f a share "
                "(cash paid lags the dividend declared), grown %.1f%%%s, discount %.1f%%"
                % (d[-1][0], dps, g * 100,
                   (" (capped at what %.0f%% of earnings paid out leaves the company able to fund)"
                    % (payout * 100)) if payout is not None and g < min(g_lt, r - MIN_SPREAD) - 1e-9 else "",
                   r * 100)}, None
    # The cash statement does not carry the dividend. Use the amount the issuer
    # announced, which is the per-share figure the model wants anyway.
    if len(declared) >= 2:
        newest = declared[-1][0]
        if newest < date.today().year - 2:
            return None, ("the last dividend declared was for %d, too old to value on" % newest)
        dps = declared[-1][1]
        g, payout, refuse = ddm_growth(st, r, g_lt, dps)
        if refuse:
            return None, refuse
        return {"value": dps * (1 + g) / (r - g), "inputs": "dividends declared per share for %d, "
                "%.3f a share, from the issuer's own exchange announcements "
                "(%d years on file), grown %.1f%%%s, discount %.1f%%"
                % (newest, dps, len(declared), g * 100,
                   (" (capped at what %.0f%% of earnings paid out leaves the company able to fund)"
                    % (payout * 100)) if payout is not None and g < min(g_lt, r - MIN_SPREAD) - 1e-9 else "",
                   r * 100)}, None
    return None, "fewer than two years of dividends paid"


def fmt_big(v):
    a = abs(v)
    for div, s in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if a >= div:
            return "%.2f%s" % (v / div, s)
    return "%.0f" % v


# ------------------------------------------------------------------ quality
def quality(ticker, st):
    a = load(os.path.join(SD, "analytics", ticker + ".json")) or {}
    m = a.get("models") or {}
    fs, out = m.get("fscore"), m.get("fscoreOutOf")
    flags = [f.get("label") for f in (a.get("flags") or []) if f.get("label")]
    if isinstance(fs, (int, float)) and out:
        ratio = fs / out
        grade = "strong" if ratio >= 0.7 else "weak" if ratio <= 0.4 else "average"
    else:
        grade, ratio = "unscored", None
    if len([f for f in (a.get("flags") or []) if f.get("severity") == "high"]) and grade == "strong":
        grade = "average"
    return {"grade": grade, "fscore": fs, "fscore_out_of": out, "flags": flags,
            "cash_conversion": next((x["value"] for x in a.get("ratios", []) if x.get("key") == "ocf_to_net_profit"), None)}


# ------------------------------------------------------------------ signal
def signal(upside, qual, spread_ratio, trend=None):
    for th, lab in BANDS:
        if upside >= th:
            sig = lab
            break
    else:
        sig = "SHORT"
    notes = []
    i = LADDER.index(sig)
    if trend and trend.get("tercile") == 0 and i > 0:
        i -= 1
        notes.append("one step down: the 6-month price trend is in the weakest third of the %s (%+.1f points "
                     "against the market); in the backtest, cheap stocks that kept falling kept lagging"
                     % (trend["exchange"], trend["vs_market_pct"]))
    elif trend and trend.get("tercile") == 2 and i < len(LADDER) - 1:
        i += 1
        notes.append("one step up: the 6-month price trend is in the strongest third of the %s (%+.1f points "
                     "against the market)" % (trend["exchange"], trend["vs_market_pct"]))
    if qual == "weak" and i > 0:
        i -= 1
        notes.append("one step more cautious: weak financial quality score")
    elif qual == "strong" and LADDER[i] == "SHORT":
        i += 1
        notes.append("moderated from SHORT to SELL: the financial quality score is strong")
    if spread_ratio is not None and spread_ratio > 2.5:
        i = clamp(i, 1, 3)
        notes.append("held back from the extreme bands: the models disagree widely")
    return LADDER[i], notes


def confidence(n_models, spread_ratio, check_status, extreme, erp_floor):
    """(high | medium | low, [reasons]). HIGH has to be earned on every count:
    three or more models that agree within 1.6x, inputs checked against the
    company's own filing, a market-implied discount rate, and an upside inside
    +/-100%. Anything that fails one test lowers it, and the reason is shown."""
    why = []
    if extreme:
        why.append("upside beyond +/-100%")
    if spread_ratio is not None and spread_ratio > 2.5:
        why.append("models disagree by %.1fx" % spread_ratio)
    if n_models == 2 and spread_ratio is not None and spread_ratio > 2:
        why.append("only two models and they differ by %.1fx" % spread_ratio)
    if why:
        return "low", why
    if n_models < 3:
        why.append("only %d models could run" % n_models)
    if spread_ratio is not None and spread_ratio > 1.6:
        why.append("models differ by %.1fx" % spread_ratio)
    if check_status != "verified":
        why.append("inputs not yet matched to the company's filing" if check_status == "unchecked"
                   else "revenue line differs from the filing")
    if erp_floor:
        why.append("discount rate at its floor: this market's own premium could not be solved")
    return ("medium" if why else "high"), why


# ------------------------------------------------------------------ main
def trend_block(q, ex):
    """The 6-month price trend as a record block, or None.

    It stands on the price history and the exchange's own median alone, so a
    security the models cannot reach still carries it: the reader of a NOT RATED
    page learns how the price has behaved even where no fair value exists.
    It never touches the fair value or the premium/discount.
    """
    if not q or "trend_tercile" not in q:
        return None
    return {"return_pct": r2(q["trend"] * 100, 1), "vs_market_pct": r2(q["trend_vs_market"] * 100, 1),
            "tercile": q["trend_tercile"], "exchange": ex, "days": TREND_DAYS,
            "reading": ["weakest third", "middle third", "strongest third"][q["trend_tercile"]]}


def quality_block(fin, st, s):
    """The quality score, or the unscored stand-in on a dated backtest run."""
    if s.get("_today"):
        return {"grade": "unscored", "fscore": None, "flags": []}
    return quality(fin, st)


def price_age(asof, today=None):
    try:
        return ((today or date.today()) - datetime.strptime(asof[:10], "%Y-%m-%d").date()).days
    except Exception:
        return None


def history_file(ex, t, s):
    for name in ("%s_%s" % (ex, t), s.get("sym") or "", t + ".JO", t + ".CA", t):
        p = os.path.join(SD, "history", name + ".json")
        if name and os.path.exists(p):
            return p
    return None


def close_on(path, day):
    """(date, close) of the last bar on or before day, from a history file."""
    d = load(path) or {}
    bars = d.get("bars") if isinstance(d, dict) else d
    best = None
    for b in bars or []:
        t, c = b.get("t"), b.get("c")
        if t and isinstance(c, (int, float)) and c > 0 and t[:10] <= day:
            if best is None or t[:10] > best[0]:
                best = (t[:10], float(c))
    return best


def check_badge(c):
    """What the board column should say about the inputs behind a rating.

    audit 2026-12-20: "Differs" was shown for any unconfirmed figure, so KCB and
    NCBA wore the same amber badge as a security whose profit could not be found
    at all. Their net profit IS printed in the audited accounts; what does not
    tie is revenue, because a Kenyan bank files on the Central Bank template,
    which prints interest income and net interest income and never a line called
    revenue. Net profit is the figure the rating is built on, so a row whose
    profit matches the filing should not be marked the same as one whose
    profit does not."""
    c = c or {}
    st = c.get("status")
    if st == "mismatch" and c.get("net_profit"):
        return "profit_matched"
    return st


def build(as_of=None, write_out=True, quiet=False):
    """as_of='YYYY-MM-DD' values every security as it stood that day: the close
    on or before that date from its price history, and statements up to the
    fiscal year before it. Used by backtest_valuation.py; nothing is written."""
    rf = risk_free()
    infl = inflation()
    global INPUT_CHECKS
    INPUT_CHECKS = (load(os.path.join(OUT, "input_checks.json")) or {}).get("checks", {})
    today = datetime.strptime(as_of, "%Y-%m-%d").date() if as_of else None
    max_fy = today.year - 1 if today else None
    if write_out:
        os.makedirs(OUT, exist_ok=True)
    universe = []
    for ex, iso in EXCHANGES.items():
        m = load(os.path.join(SD, "market_%s.json" % ex)) or {}
        for s in m.get("stocks", []):
            t = s.get("ticker") or s.get("sym")
            for cand in (t, s.get("sym"), t + ".JO", t + ".CA"):
                if cand and os.path.exists(os.path.join(SD, "financials", cand + "__income.json")):
                    universe.append((ex, iso, t, cand, s))
                    break

    # first pass: statements + trailing P/E per security, for peer multiples
    prepared = []
    for ex, iso, t, fin, s in universe:
        st = None if (ex, t) in WRONG_COMPANY_FILE else as_known_at(statements(fin), max_fy)
        if as_of:
            s = dict(s)
            hp = history_file(ex, t, s)
            c = close_on(hp, as_of) if hp else None
            s["price"], s["asOf"] = (c[1], c[0]) if c else (None, None)
            s["_today"] = today
        # Price / EPS needs no share count, so a stock without one still counts as a
        # peer (audit 2026-11-28: leaving them out skewed 12 NGX sector multiples).
        # Such a stock is not itself valued: evaluate() stops at the missing count.
        if not st:
            prepared.append((ex, iso, t, fin, s, st, None))
            continue
        px = s.get("price")
        # JSE boards quote in cents ("ZAc"): the price becomes rands here, once,
        # and every model downstream reads this figure and not s["price"].
        unit = 0.01 if (s.get("currency") or "").lower() == "zac" else 1.0
        price = px * unit if isinstance(px, (int, float)) and px > 0 else None
        # Statements filed in another currency are restated into the currency the
        # price is in - never the other way round - before the trailing P/E is
        # taken, so a translated security carries a real multiple into the peer
        # medians instead of a nonsense one. The cents factor above is applied to
        # the price alone and the rate below to the statements alone, so the two
        # never compound.
        #
        # Not on a dated backtest run: fx.json holds today's spot rate and no
        # history, so translating a 2019 statement with it would be a figure from
        # the future. Those runs keep the old refusal.
        if not as_of:
            st = translate_statements(st, price_currency(s))
        eps = ordered(st["eps"])
        pe = price / eps[-1][1] if price and eps and eps[-1][1] > 0 else None
        prepared.append((ex, iso, t, fin, s, st, {"price": price, "pe": pe}))

    # 6-month price trend against the security's own exchange. The backtest
    # (backtest_valuation.py) showed cheap stocks that kept falling kept lagging,
    # so the trend moves the signal one step either way. It never touches the
    # fair value or the premium/discount, which stay purely from the statements.
    trends = {}
    for ex, iso, t, fin, s, st, q in prepared:
        if not q or not q.get("price"):
            continue
        day = (s.get("asOf") or "")[:10]
        hp = history_file(ex, t, s)
        if not day or not hp:
            continue
        d0 = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=TREND_DAYS)).strftime("%Y-%m-%d")
        a, b = close_on(hp, d0), close_on(hp, day)
        if a and b and (datetime.strptime(d0, "%Y-%m-%d") - datetime.strptime(a[0], "%Y-%m-%d")).days <= 10:
            r6 = b[1] / a[1] - 1
            if abs(r6) < 5:
                q["trend"] = r6
                trends.setdefault(ex, []).append(r6)
    for ex, iso, t, fin, s, st, q in prepared:
        v = sorted(trends.get(ex, []))
        if q and "trend" in q and len(v) >= 9:
            med = statistics.median(v)
            q["trend_vs_market"] = q["trend"] - med
            q["trend_tercile"] = 0 if q["trend"] < v[len(v) // 3] else 2 if q["trend"] > v[2 * len(v) // 3] else 1

    peers = {}
    for ex, iso, t, fin, s, st, q in prepared:
        if q and q["pe"] and 1 < q["pe"] < 60:
            peers.setdefault((ex, s.get("sector") or ""), []).append(q["pe"])
            peers.setdefault((ex, None), []).append(q["pe"])

    # The equity premium is the one the market itself is pricing: solved per
    # exchange so the median rated security has zero upside. A fixed textbook
    # premium on top of frontier-market bill yields marked almost every stock
    # SELL, which is the assumption talking, not the companies.
    #
    # The solve deliberately runs WITHOUT the residual income model (use_rim=
    # False). The premium is one number for a whole exchange, so if the names
    # that model newly rates entered the median, the discount rate of every
    # industrial on the board would move with them: measured 2026-12-19, letting
    # them in took the NGX premium from 1.95% to 1.03% and changed the signal on
    # 35 securities the model does not even apply to. The premium therefore
    # stays solved on exactly the set of securities it was solved on before, and
    # residual income is purely additive.
    erps = {}
    for ex in EXCHANGES:
        items = [x for x in prepared if x[0] == ex]
        # How low the premium is allowed to solve. The cost of equity has to
        # clear inflation by a real margin, so where the government yield does
        # not already do that on its own the premium has to make up the rest.
        iso = items[0][1] if items else None
        floor, floor_why = 1.0, None
        ic, rc = infl.get(iso), rf.get(iso)
        if ic and rc:
            need = ic["pct"] + MIN_REAL_COST_OF_EQUITY - rc["yield"]
            if need > floor:
                floor, floor_why = round(need, 2), ic
        lo, hi = floor, 15.0
        def med_up(e):
            ups = [rec["upside_pct"] for rec in (evaluate(x, e, peers, rf, live=not as_of, use_rim=False, enrich=False) for x in items) if rec.get("upside_pct") is not None]
            return (statistics.median(ups) if len(ups) >= 5 else None), len(ups)
        m_lo, n = med_up(lo)
        if m_lo is None:
            erps[ex] = (EQUITY_RISK_PREMIUM, "default: too few rated securities to solve", n)
            continue
        if m_lo < 0:
            erps[ex] = (lo, (
                "floor %.2f%%: a %.2f%% government yield against consumer prices rising %.2f%% in %s "
                "(%s) leaves the cost of equity below inflation until the premium makes up the "
                "difference, so it is held at the least that keeps a %.1f%% real return"
                % (lo, rc["yield"], floor_why["pct"], floor_why["year"], floor_why["source"],
                   MIN_REAL_COST_OF_EQUITY)) if floor_why else
                ("floor %.1f%%: the market prices richer than any premium in range" % lo), n)
            continue
        for _ in range(30):
            mid = (lo + hi) / 2
            mm, n = med_up(mid)
            if mm is None or mm < 0:
                hi = mid
            else:
                lo = mid
        solved = round((lo + hi) / 2, 2)
        basis = "implied: median rated %s security valued at its price (%d securities)" % (ex, n)
        # Did the solve actually find the premium at which the median security sits
        # at its price, or did it stop against a bound? A bisection returns a number
        # either way, and reporting a bound as market evidence is the same false
        # confidence this audit set out to remove. The median at the answer tells
        # them apart: at a genuine solve it is zero.
        med_here, n_here = med_up(solved)
        if n_here:
            n = n_here        # the count at the answer, not at the last step of the search
        if med_here is not None and abs(med_here) > 2.0 and not floor_why:
            basis = ("held at %.2f%%: below this the discount rate comes within %.0f points of long run "
                     "growth and a perpetuity is division by almost nothing, so the premium is not taken "
                     "lower. The median rated %s security is %+.1f%% against its price at this premium, so "
                     "this is a floor and not the market's own number (%d securities)"
                     % (solved, MIN_PERP_SPREAD * 100, ex, med_here, n))
        if floor_why and solved - floor < 0.05:
            # The solve ran into the floor rather than settling above it: say which
            # one is doing the work, so the number is not read as market evidence.
            basis = ("floor %.2f%%: a %.2f%% government yield against consumer prices rising %.2f%% in "
                     "%s (%s) would otherwise put the cost of equity below inflation; the market itself "
                     "prices richer still (%d securities)"
                     % (floor, rc["yield"], floor_why["pct"], floor_why["year"],
                        floor_why["source"], n))
        erps[ex] = (solved, basis, n)
        if os.environ.get("MX_ERP_SWEEP"):
            # What the board looks like at each premium, so the solved number can be
            # judged rather than taken on faith: the share of the board that would
            # read cheap, and how far the median sits from its price.
            print("  %s sweep (risk free %.2f%%, inflation %.2f%%):"
                  % (ex, (rc or {}).get("yield") or 0.0, (ic or {}).get("pct") or 0.0), flush=True)
            for e in (1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0):
                ups = [rec["upside_pct"] for rec in
                       (evaluate(x, e, peers, rf, live=not as_of, use_rim=False, enrich=False) for x in items)
                       if rec.get("upside_pct") is not None]
                if not ups:
                    continue
                cheap = 100.0 * sum(1 for u in ups if u > 0) / len(ups)
                print("    premium %4.1f%%  median upside %+7.1f%%  cheap %5.1f%%  spread r-g %.2f pts"
                      % (e, statistics.median(ups), cheap, e + 2.0), flush=True)
    if not quiet:
        print("implied equity premium:", {k: v[0] for k, v in erps.items()})

    index, counts, recs = [], {}, []
    for x in prepared:
        erp, basis, _n = erps[x[0]]
        # A dated backtest run reads the signal and the upside only, so it does
        # not pay for the descriptive blocks a written record carries.
        rec = evaluate(x, erp, peers, rf, basis, live=not as_of, enrich=write_out)
        recs.append(rec)
        if write_out:
            write(x[0], x[2], rec, index, counts)
    if not write_out:
        return recs

    with open(os.path.join(OUT, "index.json"), "w", encoding="utf-8") as f:
        json.dump({"built": time.strftime("%Y-%m-%d %H:%M"), "count": len(index), "signals": counts,
                   "securities": index}, f, ensure_ascii=False)
    print("valuation: %d securities -> %s" % (len(index), counts))
    return recs


def evaluate(item, erp, peers, rf, erp_basis="fixed", live=True, use_rim=True, enrich=True):
    rec = _evaluate(item, erp, peers, rf, erp_basis, live, use_rim, enrich)
    if not rec.get("needed"):
        rec.pop("needed", None)
    return rec


def _evaluate(item, erp, peers, rf, erp_basis="fixed", live=True, use_rim=True, enrich=True):
    # live=False means a dated backtest run: see the dividend note below.
    #
    # enrich=False is the equity-premium solver's own pass over the board. It
    # reads upside_pct and nothing else, so the descriptive blocks a NOT RATED
    # security carries (its last close, trend, quality score, and what each model
    # found) are not built there. The solved premium is therefore exactly what it
    # was before those blocks existed, and the solver does not pay for them.
    ex, iso, t, fin, s, st, q = item
    rec = {"ticker": t, "exchange": ex, "name": s.get("name"), "sector": s.get("sector"),
           "built": time.strftime("%Y-%m-%d %H:%M"), "signal": "NOT RATED", "reasons": [], "needed": []}
    price, age = (q or {}).get("price"), price_age(s.get("asOf") or "", s.get("_today"))
    px_ccy = price_currency(s)
    st_ccy = (st or {}).get("currency")
    ccy_ok = not (st or {}).get("fx_error") and not (st_ccy and px_ccy and st_ccy.upper() != px_ccy.upper())

    # The last close, the 6-month trend, the quality score and the filing check
    # stand on the price history, the analytics file and the filing alone: none
    # of them needs a fair value. They are recorded before anything that can hold
    # the security, so a page that carries NOT RATED still carries them.
    rec["price"] = {"value": r2(price, 4), "currency": st_ccy if (ccy_ok and st_ccy) else (px_ccy or st_ccy),
                    "as_of": s.get("asOf"), "quoted": s.get("price"), "quoted_unit": s.get("currency")}
    rec["trend"] = trend_block(q, ex)
    # Shown on the panel, not hidden: which rate, which way round, which date,
    # and which other listed lines share these accounts. Both belong to a held
    # security as much as to a rated one - more so, since they are why it is held.
    if (st or {}).get("fx"):
        rec["fx_translation"] = st["fx"]
    if (st or {}).get("dlc"):
        rec["dlc_lines"] = [{"line": nm, "shares": sh, "this_line": nm == fin} for nm, sh in st["dlc"]]
    if not s.get("_today"):
        rec["input_check"] = INPUT_CHECKS.get("%s_%s" % (ex, t))
    # A trailing P/E is price over the EPS the company printed. It needs no model
    # and no share count, so it is shown wherever both sides are real and in the
    # same currency.
    if ccy_ok and q and q.get("pe") is not None:
        rec["pe"] = r2(q["pe"], 2)
    # The quality score reads a file, so the premium solver's pass does not take it.
    if enrich:
        rec["quality"] = quality_block(fin, st, s)

    if not st:
        rec["reasons"].append("no annual statements on file")
        rec["needed"].append("a full-year income statement: the financial statement file on disk for this "
                             "security carries no annual (FY) column, only interim periods")
        return rec
    if not st.get("shares"):
        rec["reasons"].append("shares outstanding not on file")
        rec["needed"].append("the number of shares in issue, which every per-share value is divided by; "
                             "the revenue and net profit estimates below do not need it and are shown")
    # One set of group accounts behind more than one listed line. Dividing group
    # profit, equity or cash flow by a single line's share count overstates every
    # per share figure, because the printed EPS is struck on the lines together.
    # Ninety One is the worked case: a 32.50 share carried a fair value of 190.77.
    # Valuing this properly needs the combined base, or each line's own claim on
    # the group, and neither is on file. A held security is the honest answer; a
    # confident number built on the wrong denominator is not. This also catches a
    # preference line measured against the ordinary accounts, KPLC's P4 and P7.
    #
    # Nothing here says the accounts are wrong: they are the group's own and are
    # correctly filed. It is the denominator that is missing, so the statements,
    # the estimates and the quality score below are all sound and are shown.
    if st.get("dlc"):
        others = ", ".join("%s (%s shares)" % (nm, fmt_big(sh))
                           for nm, sh in st["dlc"] if nm != fin)
        rec["reasons"].append(
            "these accounts are filed under more than one listed line, with a "
            "different share count on each: %s. The figures are the group's, so "
            "dividing them by this line's count alone overstates every per share "
            "figure; the combined base is not on file" % (others or "another line"))
        rec["needed"].append("the share base the group's own earnings per share is struck on, across every "
                             "listed line (%s and this one), or this line's own claim on the group. The "
                             "accounts below are correct and are the group's; only the denominator is "
                             "missing" % (others or "the other line"))
    if st.get("fx_error"):
        # translate_statements() has already refused and said why. The reason is
        # recorded and the page still carries everything that does not need the
        # statements and the price to be in one currency.
        rec["reasons"].append(st["fx_error"])
        rec["needed"].append("a %s/%s rate no more than %d days old in static_data/fx.json, to put the "
                             "statements and the price in one currency; the estimates below are in %s, "
                             "as filed" % (st_ccy, px_ccy, MAX_FX_AGE_DAYS, st_ccy))
    elif not ccy_ok:
        # Fallback for a pair translate_statements() leaves alone entirely.
        rec["reasons"].append("statements are in %s but the price is in %s" % (st_ccy, px_ccy))
        rec["needed"].append("the %s to %s rate on the closing date, to put the statements and the price in "
                             "one currency; the estimates below are in %s, as reported" % (st_ccy, px_ccy, st_ccy))
    rf_c = rf.get(iso)
    if not rf_c:
        rec["reasons"].append("no government yield on file for %s" % iso)
        rec["needed"].append("a government bond or bill yield for %s, which sets the discount rate every "
                             "model uses" % iso)
        return rec
    r = (rf_c["yield"] + erp) / 100
    g_lt = min(clamp((rf_c["yield"] - 2) / 100, 0.03, 0.25), r - MIN_SPREAD)
    rec["discount_rate"] = {"pct": r2(r * 100, 2), "risk_free": rf_c, "equity_risk_premium_pct": erp, "premium_basis": erp_basis}

    # Scale check: the EPS the company printed against net profit / shares.
    #
    # These are not the same measure and are not meant to agree. IAS 33 computes
    # basic EPS on the profit attributable to ordinary equity holders of the
    # parent, over the weighted average number of ordinary shares in issue
    # during the year. This ratio uses consolidated profit, which still carries
    # the non-controlling interests, over the share count on file at the period
    # end. A group that owns 60% of its subsidiaries reports a gap of exactly
    # that shape and is correctly stated. Preference dividends come out of the
    # numerator too, and shares issued mid-year pull the two denominators apart.
    #
    # The old test allowed a flat 43% either way and then refused to rate the
    # security, which failed Unga, Car & General, TPS Eastern Africa, Crown,
    # Centum and Home Afrika for reporting their own minorities honestly. Unga
    # prints EPS 3.27 on group profit of 404.6m against 75.7m shares; the
    # residual is its minorities, not an error.
    #
    # What is worth catching is a share count or a statement scale wrong by an
    # order of magnitude, because the dividend and cash flow models divide by
    # that count. A minority holding cannot produce a tenfold gap. The filed EPS
    # needs no repair either way: it is audited, and pe_model already values on
    # it rather than on anything derived here.
    eps, npf = dict(ordered(st["eps"])), dict(ordered(st["net_profit"]))
    common = [y for y in eps if y in npf] if st.get("shares") else []
    if common:
        y = max(common)
        implied = npf[y] / st["shares"]
        ratio = implied / eps[y] if eps[y] and implied else None
        if ratio is not None and not (0.1 < ratio < 10.0):
            rec["reasons"].append("FY%d EPS %.3f against net profit / shares %.3f is a factor of %.0f apart, "
                                  "which the interests of a minority cannot account for; the share count or "
                                  "the scale of the statements is wrong"
                                  % (y, eps[y], implied, max(ratio, 1 / ratio)))
        elif ratio is not None and not (0.7 < ratio < 1.43):
            rec["eps_basis"] = ("FY%d EPS of %.3f is the figure the company printed, on the profit "
                                "belonging to its ordinary shareholders. Consolidated profit over the "
                                "shares on file gives %.3f; the difference is what belongs to minority "
                                "holdings in the group, and to any preference dividend. The earnings "
                                "multiple uses the printed figure."
                                % (y, eps[y], implied))
    if price is None:
        rec["reasons"].append("no closing price")
        rec["needed"].append("a closing price for this line: the exchange's board carries no quote for it")
    elif age is None or age > MAX_PRICE_AGE_DAYS:
        rec["reasons"].append("closing price is %s days old" % age)
        rec["needed"].append("a close no more than %d days old; the last one on file is %s, %s days back, and a "
                             "premium or discount measured against a stale price is not a current call"
                             % (MAX_PRICE_AGE_DAYS, s.get("asOf") or "-", age))

    guidance = load(os.path.join(GUIDE, "%s_%s.json" % (ex, t)))
    est, why = estimates(st, g_lt, guidance)
    rec["estimates"] = est
    rec["guidance"] = guidance

    # Fact check against the company's own full-year filing on disk
    # (verify_valuation_inputs.py). Net profit drives EPS, P/E and book value, so
    # a net profit that a readable filing does not print holds the signal back.
    if not s.get("_today"):
        chk = INPUT_CHECKS.get("%s_%s" % (ex, t))
        rec["input_check"] = chk
        if chk and chk.get("status") == "mismatch" and not chk.get("net_profit"):
            npv = (chk.get("figures") or {}).get("net_profit")
            rec["reasons"].append("held for review: %s net profit %s is not printed in the company's full-year "
                                  "filing on file (%s)" % (chk["fy"], fmt_big(npv) if npv else "-",
                                                           (chk.get("documents") or ["-"])[0].split("/")[-1]))
            rec["needed"].append("a reading of %s net profit against the company's own full-year filing by a "
                                 "person; until the figure on file is matched to the document, every model "
                                 "built on it is held" % chk["fy"])
    if not est:
        rec["reasons"].append(why)
        rec["needed"].append("three or more consecutive years of reported revenue, with a net profit figure in "
                             "the same years: a growth rate and a margin cannot be measured from less"
                             if "three consecutive" in (why or "") else
                             "revenue and net profit history the estimate can stand on (%s)" % why)
    # Audit 2026-11-28: a trailing P/E under 3 (Kenya Power 1.7, Sanlam 1.7, Calgro
    # 1.8) is almost always a one-off gain or a misstated figure, and every model
    # built on those earnings inherits it. Held until a person checks the year.
    if q.get("pe") is not None and q["pe"] < MIN_OWN_PE:
        rec["reasons"].append("held for review: trailing P/E %.1f implies earnings that are probably one-off "
                              "(a disposal or revaluation gain) or misstated" % q["pe"])
        rec["needed"].append("a reading of the latest year's net profit by a person: at a trailing P/E of %.1f "
                             "the market is not pricing these earnings as repeatable, and every model built on "
                             "them would inherit that" % q["pe"])
    # Net profit above pre-tax or operating profit can only come from gains outside
    # the operating business (a sale of a division, discontinued operations). Audit
    # 2026-11-28: Life Healthcare FY2025 net profit 3,864m on a pre-tax LOSS of 620m
    # was carrying a BUY. Those earnings do not repeat, so the stock is held.
    oneoff = one_off_earnings(st)
    if oneoff:
        rec["reasons"].append("held for review: " + oneoff)
        rec["needed"].append("a year of earnings from the operating business: the latest one carries gains "
                             "that do not repeat, so a value built on it would be too high")
    # statements more than a year behind are not a basis for a current call
    if est and est.get("history") and not s.get("_today"):
        fy_last = int(est["history"][-1]["period"][2:])
        if fy_last < date.today().year - 1:
            rec["reasons"].append("stale: the latest reported year is FY%d" % fy_last)
            rec["needed"].append("the FY%d annual report: the newest full year on file is FY%d, and a call "
                                 "made on it would be at least a year behind the company"
                                 % (date.today().year - 1, fy_last))

    # Each model's value, and the reason it could or could not run, stands on the
    # statements alone; so does the quality score. A security held for review is
    # told exactly what every model found, because that is what a reader needs in
    # order to judge the hold. The fair value, the premium or discount and the
    # signal still need the two-model quorum, which is below the gate: nothing
    # here can produce one.
    # A line whose share count is not the base its own earnings per share is
    # struck on (st["dlc"]) is not runnable either: every per-share model would
    # divide by the wrong denominator, which is the guard's whole point.
    runnable = bool(st.get("shares")) and price is not None and ccy_ok and not st.get("dlc")
    is_fin = bool(FINANCIAL_SECTOR.search(s.get("sector") or "")) and \
        t not in NOT_FINANCIAL.get(ex, {})
    models, vals = {}, []
    if runnable and (enrich or not rec["reasons"]):
        models, vals = run_models(ex, t, s, st, q, r, g_lt, est, peers, price, live, is_fin, use_rim)
        rec["models"] = models
        if len(vals) < 2:
            rec["reasons"].append("only %d valuation model could run; two are needed" % len(vals))
            rec["needed"].append("a second model that can run on these statements; each of the others stopped "
                                 "where the statements ran out, not at a view on the company")
            for m in models.values():
                if not m["value"]:
                    rec["needed"].append("%s - %s" % (m["label"], (m.get("why") or "no positive value").rstrip(".")))
    qual = rec.get("quality")
    if qual is None and (enrich or not rec["reasons"]):
        qual = rec["quality"] = quality_block(fin, st, s)
    if rec["reasons"]:
        return rec
    return _rate(rec, item, erp_basis, est, qual, vals, price, is_fin)


def run_models(ex, t, s, st, q, r, g_lt, est, peers, price, live, is_fin, use_rim=True):
    """({key: model block}, [usable values]) for one security."""
    sec_pe = peers.get((ex, s.get("sector") or ""), [])
    if len(sec_pe) >= 4:
        peer_pe, peer_basis = statistics.median(sec_pe), "%s sector median (%d peers)" % (s.get("sector"), len(sec_pe))
    else:
        allp = peers.get((ex, None), [])
        peer_pe = statistics.median(allp) if len(allp) >= 8 else None
        peer_basis = "%s market median (%d stocks)" % (ex, len(allp))

    models = {}
    # Residual income stands in for the cash flow model, and ONLY there: it is
    # registered for exactly the securities dcf() is withheld from.
    rim_slot = ((("rim", "Residual income", lambda: rim_model(st, r)),)
                if (is_fin and RIM_ENABLED and use_rim) else ())
    for key, label, fn in (
        ("dcf", "Discounted free cash flow",
         (lambda: (None, "not used for banks and insurers: their operating cash flow moves with deposits and claims")) if is_fin
         else (lambda: dcf(st, r, g_lt, est)) if est
         else (lambda: (None, "no revenue estimates to build a cash flow path on"))),
        ("pe", "Peer earnings multiple", lambda: pe_model(st, peer_pe, peer_basis, q.get("pe"))),
        ("pb", "Justified price to book", lambda: pb_model(st, r, g_lt)),) + rim_slot + (
        # as_of means a backtest. The dividend file is today's only, with no
        # historical snapshot, so feeding it to a run dated years ago would
        # let the model see dividends that had not been declared yet and
        # flatter the very track record the reader checks it against.
        ("ddm", "Dividend discount",
         lambda: ddm(st, r, g_lt, declared_dps(ex, t) if live else ())),
    ):
        res, why = fn()
        if res and res["value"] > 0:
            ratio = res["value"] / price
            if not (MODEL_SANE[0] <= ratio <= MODEL_SANE[1]):
                # A model 10x away from the market is almost always a unit or
                # scale mismatch between statements (thousands vs units), not a
                # valuation; it is shown with its value but kept out of the median.
                models[key] = {"label": label, "value": None, "excluded_value": r2(res["value"], 4),
                               "inputs": res["inputs"],
                               "why": "excluded: %.2fx the price, outside the %.1fx to %.0fx range a real "
                                      "valuation falls in; this points to a unit mismatch in the statements"
                                      % (ratio, MODEL_SANE[0], MODEL_SANE[1])}
                continue
            models[key] = {"label": label, "value": r2(res["value"], 4), "inputs": res["inputs"]}
        else:
            models[key] = {"label": label, "value": None, "why": why or "model gave no positive value"}
    # One model far from the others: with three or more, drop the one furthest
    # (in log terms) from the median of the rest, once, and say so.
    usable = {k: m["value"] for k, m in models.items() if m["value"]}
    if len(usable) >= 3 and max(usable.values()) / min(usable.values()) > OUTLIER_SPREAD:
        import math
        def dist(k):
            rest = [v for kk, v in usable.items() if kk != k]
            return abs(math.log(usable[k] / statistics.median(rest)))
        worst = max(usable, key=dist)
        m = models[worst]
        models[worst] = {"label": m["label"], "value": None, "excluded_value": m["value"], "inputs": m["inputs"],
                         "why": "excluded as an outlier: furthest from the other models"}
    return models, [m["value"] for m in models.values() if m["value"]]


def _rate(rec, item, erp_basis, est, qual, vals, price, is_fin):
    """The fair value, the premium or discount, the signal and its confidence.

    Only reached when nothing held the security: rec["reasons"] is empty and at
    least two independent models produced a value.
    """
    ex, iso, t, fin, s, st, q = item
    r = rec["discount_rate"]["pct"] / 100
    fair = statistics.median(vals)
    spread_ratio = max(vals) / min(vals)
    upside = fair / price - 1
    trend = rec["trend"] = rec.get("trend") or trend_block(q, ex)
    sig, notes = signal(upside, "unscored" if is_fin else qual["grade"], spread_ratio, trend)
    # A buy call cannot sit on top of estimates that forecast a loss next year.
    nxt = (est.get("forecast") or [{}])[0].get("net_profit")
    if nxt is not None and nxt <= 0 and sig in ("BUY", "ACCUMULATE"):
        notes.append("capped at HOLD: the estimates forecast a loss for %s" % est["forecast"][0]["period"])
        sig = "HOLD"
    if is_fin:
        notes.append("quality score not applied: the F-score is built for industrial balance sheets, not banks and insurers")

    # An upside beyond +/-100% is not a price target anyone should act on: it is
    # nearly always a one-off profit, a unit problem or a model at the edge of its
    # range. The signal is held inside SELL..ACCUMULATE and the page says so.
    extreme = abs(upside) > EXTREME_UPSIDE
    if extreme:
        i = clamp(LADDER.index(sig), 1, 3)
        if LADDER[i] != sig:
            notes.append("held back from %s: an upside of %+.0f%% is beyond the range this model can be trusted "
                         "on (usually a one-off profit or a figure in different units)" % (sig, upside * 100))
            sig = LADDER[i]
    erp_floor = "floor" in (erp_basis or "")
    chk_status = (rec.get("input_check") or {}).get("status", "unchecked")
    conf, conf_why = confidence(len(vals), spread_ratio, chk_status, extreme, erp_floor)
    # BUY is the strongest call, so it has to be earned on every count. In the
    # backtest (2026-11-28) BUY calls below that bar lagged their market (median
    # -8.5%, 43% beat it) while ACCUMULATE beat it 56% of the time.
    if sig == "BUY" and conf != "high":
        sig = "ACCUMULATE"
        notes.append("BUY needs high confidence (three or more agreeing models, inputs matched to the filing, "
                     "a market-implied discount rate); shown as ACCUMULATE")
    rec.update({
        "fair_value": r2(fair, 4),
        "fair_value_range": [r2(min(vals), 4), r2(max(vals), 4)],
        "upside_pct": r2(upside * 100, 1),
        "upside_extreme": extreme,
        "premium_discount": "discount" if upside > 0 else "premium",
        "premium_discount_pct": r2(abs(price / fair - 1) * 100, 1),
        "signal": sig,
        "signal_notes": notes,
        "confidence": conf,
        "confidence_why": conf_why,
        "models_used": len(vals),
        "model_spread": r2(spread_ratio, 2),
        "pe": r2(q["pe"], 2),
        "short_note": None if ex == "JSE" else
            "Short selling is not generally available to retail investors on the %s; read SHORT as a strong sell." % ex,
    })
    return rec



def write(ex, t, rec, index, counts):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", t)
    with open(os.path.join(OUT, "%s_%s.json" % (ex, safe)), "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    counts[rec["signal"]] = counts.get(rec["signal"], 0) + 1
    index.append({"ticker": t, "exchange": ex, "name": rec.get("name"), "sector": rec.get("sector"),
                  "signal": rec["signal"], "upside_pct": rec.get("upside_pct"),
                  "upside_extreme": rec.get("upside_extreme"), "confidence": rec.get("confidence"),
                  "price": (rec.get("price") or {}).get("value"), "currency": (rec.get("price") or {}).get("currency"),
                  "fair_value": rec.get("fair_value"), "models_used": rec.get("models_used"),
                  "check": check_badge(rec.get("input_check")),
                  "trend_step": (-1 if any(n.startswith("one step down: the 6-month") for n in rec.get("signal_notes") or [])
                                 else 1 if any(n.startswith("one step up: the 6-month") for n in rec.get("signal_notes") or [])
                                 else 0),
                  "reason": (rec.get("reasons") or [None])[0]})


if __name__ == "__main__":
    build()
