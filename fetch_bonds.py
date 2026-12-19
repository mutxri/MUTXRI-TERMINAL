#!/usr/bin/env python3
"""fetch_bonds.py - recurring bond & treasury board builder for the BND panel.

Writes static_data/bonds.json from FREE, dated, recurring primary sources for
the four MUTXRI exchanges. Every row carries its own asOf date where the source
publishes one, and a per-row source + source_url so any figure can be traced.

Sources (all free, no key, no account; verified live before wiring - re-verify
if a source changes its page):
  NSE Kenya   KES  CBK Treasury Bills  https://www.centralbank.go.ke/bills-bonds/treasury-bills/
                   fields: tenor, issue number, next auction date,
                           previous average interest rate            (rate rows are UNDATED)
              KES  CBK Treasury Bonds  https://www.centralbank.go.ke/bills-bonds/treasury-bonds/
                   fields: issue date, issue no, ISIN, tenor, face value,
                           maturity date, coupon rate, redemption yield (dated by issue date)
  NGX Nigeria NGN  CBN Government Securities (JSON)
                   https://www.cbn.gov.ng/api/GetAllSecuritiesNTB
                   fields: auctionDate, securityType, tenor, maturityDate,
                           rate (marginal), rateDescription, rangeBid,
                           successfulBidRates, totalSubscription, totalSuccessful,
                           amtOffered, netValue                            (dated by auctionDate)
  JSE South Africa ZAR  worldgovernmentbonds.com sovereign curve (JSON POST)
                   https://www.worldgovernmentbonds.com/wp-json/country/v1/main
                   fields: lastDataValDesc (date), bond10y, mainTable curve rows
                           (residual maturity -> annualized yield)   (dated)
  EGX Egypt   EGP  CBE EGP T-Bills      https://www.cbe.org.eg/en/auctions/egp-t-bills
                   fields: ISIN, tenor (days), auction date, issue date,
                           maturity date, weighted avg yield, min/max yield (dated by auction date)
              EGP  CBE EGP T-Bonds Fixed Coupon
                   https://www.cbe.org.eg/en/auctions/egp-t-bonds-fixed-coupon
                   fields: ISIN, tenor (years), auction/issue/maturity date,
                           coupon rate, weighted avg yield                 (dated by auction date)

The worldgovernmentbonds.com constant-maturity sovereign curve is added for all
four countries as an extra dated sovereign layer; those rows are labelled
"(constant maturity)" and are NOT the same instrument as any named bond.

HONESTY (the standing data rule):
  * A blank is honest, an invented number is not. A field the source does not
    publish is emitted as null with a "reason" saying so - never derived, never
    interpolated, never copied from a sibling row.
  * If a source publishes no date for a figure, the row is marked undated and
    carries the reason. No date is ever invented.
  * The pre-existing curated instruments are never dropped. Where a new source
    confirms the same instrument (exact normalised name, and a matching tenor
    where both carry one), the sourced value replaces the curated value and the
    identity is kept. Where it cannot be confirmed, the instrument is carried
    forward and marked unconfirmed with the reason.

No output value uses an em dash or en dash: our own labels use a plain ASCII
hyphen. (Source-supplied strings are left verbatim.)
"""

import datetime
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
SD = os.path.join(BASE, "static_data")
OUT = os.path.join(SD, "bonds.json")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

MONTHS = {m: i + 1 for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"])}

TODAY = datetime.date.today()


# --------------------------------------------------------------- fetch utils
class SourceBlocked(RuntimeError):
    """A publisher refused automation, rather than a request going wrong.

    Kept apart from an ordinary failure on purpose. A timeout or a 502 is a
    blip and the right answer is to keep the rows already on file and say
    nothing alarming. A bot challenge or a firewall rejection is not a blip:
    it will still be there on the next run and on the one after that, and
    rows whose source is behind one must stop describing themselves as
    sourced however long it lasts. These are not worked around: defeating a
    publisher's bot protection is not something this project does, so the
    honest move is to name the block and let the board show its age."""


# What a refusal looks like from the services this file reads. These are read
# from the response, never sent: nothing here is an attempt to get past them.
_BLOCK_MARKS = (
    ("sucuri_cloudproxy_js", "a Sucuri CloudProxy javascript challenge"),
    ("cloudproxy", "a Sucuri CloudProxy javascript challenge"),
    ("Request Rejected", "an F5 BIG-IP firewall rejection"),
    ("support ID is", "an F5 BIG-IP firewall rejection"),
    ("Attention Required", "a Cloudflare challenge"),
    ("cf-browser-verification", "a Cloudflare challenge"),
    ("Checking your browser", "a Cloudflare challenge"),
    ("_Incapsula_Resource", "an Imperva Incapsula challenge"),
    ("Javascript is required", "a javascript challenge"),
)


def _blocked_as(body, status=None):
    """The name of the wall, if the answer is a wall rather than the page."""
    t = body if isinstance(body, str) else ""
    for mark, what in _BLOCK_MARKS:
        if mark.lower() in t.lower():
            return what
    if status == 307 and "location" not in t.lower() and len(t) < 4000:
        return "a redirect challenge that serves no destination"
    return None


def _ssl_ctx():
    """Verify certificates against an up to date bundle.

    The Central Bank of Egypt sends its own root in the chain. OpenSSL will not
    trust a self signed certificate it does not already hold, so without a
    current bundle the request dies reporting a self signed certificate, which
    reads like a broken server and is not. Verification is never switched off
    here: a bad certificate should stop a fetch."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001 - fall back to whatever the platform trusts
        return None


def _host(url):
    m = re.match(r"https?://([^/]+)", url or "")
    return m.group(1) if m else (url or "a source")


def http_get(url, headers=None, timeout=45, retries=2):
    h = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
                body = r.read().decode("utf-8", "replace")
            wall = _blocked_as(body, getattr(r, "status", None))
            if wall:
                raise SourceBlocked("%s refuses automated requests (%s)"
                                    % (_host(url), wall))
            return body
        except SourceBlocked:
            raise      # retrying a wall just asks it the same question again
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                pass
            wall = _blocked_as(body, e.code)
            if wall:
                raise SourceBlocked("%s refuses automated requests (%s)"
                                    % (_host(url), wall)) from e
            last = e
        except Exception as e:  # noqa: BLE001 - report, never crash the run
            last = e
    raise last


def http_post_json(url, payload, headers=None, timeout=45, retries=1):
    body = json.dumps(payload).encode("utf-8")
    h = {"User-Agent": UA, "Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        h.update(headers)
    last = None
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=h, method="POST")
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
                raw = r.read().decode("utf-8", "replace")
            wall = _blocked_as(raw, getattr(r, "status", None))
            if wall:
                raise SourceBlocked("%s refuses automated requests (%s)"
                                    % (_host(url), wall))
            return json.loads(raw)
        except SourceBlocked:
            raise
        except Exception as e:  # noqa: BLE001
            last = e
    raise last


def text_of(html):
    """Visible text: strip script/style/tags, collapse whitespace."""
    h = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    h = re.sub(r"<style[\s\S]*?</style>", " ", h, flags=re.I)
    h = re.sub(r"<[^>]+>", " ", h)
    h = h.replace("&nbsp;", " ").replace("&amp;", "&").replace("&#39;", "'")
    h = h.replace("&quot;", '"').replace("&rsquo;", "'").replace("&#8217;", "'")
    return re.sub(r"\s+", " ", h)


def iso(d):
    return d.strftime("%Y-%m-%d") if isinstance(d, datetime.date) else ""


def norm(s):
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", str(s or "").lower()).split())


def fnum(x):
    try:
        v = float(str(x).replace(",", "").strip())
        return v
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------- shared row factory
def row(**kw):
    r = {
        "exchange": kw.get("exchange", ""),
        "currency": kw.get("currency", ""),
        "instrument": kw.get("instrument", ""),
        "symbol": kw.get("symbol", ""),
        "type": kw.get("type", "sovereign"),
        "tenor": kw.get("tenor", ""),
        "coupon": kw.get("coupon"),
        "maturity": kw.get("maturity", ""),
        "yield": kw.get("yld"),
        "price": kw.get("price"),
        "asOf": kw.get("asOf", ""),
        "source": kw.get("source", ""),
        "source_url": kw.get("source_url", ""),
        "status": kw.get("status", "sourced"),
        "undated": bool(kw.get("undated")),
        "reason": kw.get("reason", ""),
    }
    return r


# ================================================================== KENYA
CBK_BILLS_URL = "https://www.centralbank.go.ke/bills-bonds/treasury-bills/"
CBK_BONDS_URL = "https://www.centralbank.go.ke/bills-bonds/treasury-bonds/"
CBK_BILLS_SRC = "Central Bank of Kenya - Treasury Bills (previous average rate)"
CBK_BONDS_SRC = "Central Bank of Kenya - Treasury Bonds Auction Results"


def fetch_cbk_bills():
    """3 T-bill rows. The on-offer block publishes the NEXT auction date and the
    PREVIOUS average rate; the date of the auction that produced the rate is not
    on the page, so the rate row is emitted undated with the reason."""
    html = http_get(CBK_BILLS_URL)
    t = text_of(html)
    i = t.find("Treasury Bills on Offer")
    seg = t[i:i + 2500] if i >= 0 else t
    out = []
    for tenor, label in (("91d", "91"), ("182d", "182"), ("364d", "364")):
        m = re.search(
            r"[- ]?%s-?DAY[\s\S]{0,260}?"
            r"Previous Average Interest Rate:\s*([0-9]+(?:\.[0-9]+)?)" % label, seg)
        if not m:
            continue
        y = fnum(m.group(1))
        nm = {"91d": "91-day T-bill", "182d": "182-day T-bill", "364d": "364-day T-bill"}[tenor]
        out.append(row(
            exchange="NSE", currency="KES", instrument=nm, symbol="", type="sovereign",
            tenor=tenor, yld=y, asOf="", undated=True,
            source=CBK_BILLS_SRC, source_url=CBK_BILLS_URL,
            reason=("CBK's on-offer page publishes the previous average rate and the "
                    "NEXT auction date only; the date of the auction that set this "
                    "rate is not published, so the row is undated")))
    return out


def fetch_cbk_bonds():
    """Treasury Bonds Auction Results table: each completed issue/reopen with its
    own issue date, coupon and redemption yield. Bounded to the most recent
    issues (the table runs back to 2007)."""
    html = http_get(CBK_BONDS_URL)
    m = re.search(r"<table[^>]*>[\s\S]*?Redemption[\s\S]*?</table>", html, re.I)
    if not m:
        return []
    rows = re.findall(r"<tr[\s\S]*?</tr>", m.group(0), re.I)
    good = []
    for r in rows:
        cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip()
                 for c in re.findall(r"<t[dh][\s\S]*?</t[dh]>", r, re.I)]
        cells = [c for c in cells if c]
        if len(cells) == 8 and re.match(r"\d{2}/\d{2}/\d{4}", cells[0]):
            good.append(cells)

    def dt(s):
        dd, mm, yy = s.split("/")
        try:
            return datetime.date(int(yy), int(mm), int(dd))
        except ValueError:
            return None

    good = [(dt(c[0]), c) for c in good if dt(c[0])]
    # one row per bond series (ISIN), keeping the most recent auction result
    best = {}
    for d, c in good:
        isin = c[2]
        if isin not in best or d > best[isin][0]:
            best[isin] = (d, c)
    ordered = sorted(best.values(), key=lambda x: x[0], reverse=True)
    out = []
    for d, c in ordered[:8]:
        issue_no, isin, tenor, maturity, coupon, ryield = c[1], c[2], c[3], c[5], c[6], c[7]
        mat = dt(maturity)
        out.append(row(
            exchange="NSE", currency="KES",
            instrument="%s (%sy)" % (issue_no, tenor), symbol=isin, type="sovereign",
            tenor="%sy" % tenor, coupon=fnum(coupon), maturity=iso(mat),
            yld=fnum(ryield), asOf=iso(d),
            source=CBK_BONDS_SRC, source_url=CBK_BONDS_URL,
            reason=("asOf is the issue/reopen date for this auction result; the table "
                    "is auction-driven and its newest row lags live dates")))
    return out


# ===================================================== KENYA, CORPORATE BOARD
# The CBK sources above publish government paper only: that is what a central
# bank auctions. Corporate paper trades on the exchange, so it has to come from
# the exchange's own daily bond price list, which carries every listed note with
# its ISIN, dates, coupon and, where it traded, its yield and price.
NSE_STATS_URL = "https://www.nse.co.ke/dataservices/market-statistics/"
NSE_CORP_SRC = "Nairobi Securities Exchange - daily bond price list, corporate board"
NSE_TSY_SRC = "Nairobi Securities Exchange - daily bond price list, government board"

# The price list's columns, left to right. The parser does not hardcode where
# they sit: it reads the header's own x positions and maps them onto this order,
# so a layout shift moves the columns without silently mislabelling a figure.
_NSE_COLS = ["isin", "issue", "maturity", "days", "outstanding", "coupon_type",
             "coupon_rate", "traded_yield", "dirty", "clean", "previous",
             "value_traded"]
_NSE_HDR_WORDS = {"ISIN", "Date", "Days", "Outstanding", "Coupon", "Traded",
                  "Yield", "Dirty", "Clean", "Previous"}


def _nse_bond_pdf_url():
    """Take the price list the exchange links right now. The filename carries a
    date and the list is not published on weekends or holidays, so guessing
    today's filename would 404 on a Sunday and, worse, could land on a stale one."""
    html = http_get(NSE_STATS_URL)
    hits = re.findall(r'href="([^"]*BondPrices[^"]*\.pdf)"', html, re.I)
    if not hits:
        raise RuntimeError("no BondPrices PDF is linked on the NSE market statistics page")
    return hits[0]


def _nse_pdf_asof(url, doc):
    """The board's own date. Read it from the page and check the filename agrees:
    these two disagreeing means the exchange reposted a file under a new name,
    and a bond board carrying the wrong date is worse than no board."""
    head = doc[0].get_text() if doc.page_count else ""
    m = re.search(r"([A-Z][a-z]+)\s+(\d{1,2}),\s*(20\d\d)", head)
    page_date = None
    if m:
        try:
            page_date = datetime.datetime.strptime(
                "%s %s %s" % (m.group(1)[:3], m.group(2), m.group(3)), "%b %d %Y").date()
        except ValueError:
            page_date = None
    f = re.search(r"BondPrices_(\d{1,2})-([A-Za-z]{3})-(20\d\d)", url)
    file_date = None
    if f:
        try:
            file_date = datetime.datetime.strptime(
                "%s %s %s" % (f.group(2), f.group(1), f.group(3)), "%b %d %Y").date()
        except ValueError:
            file_date = None
    if page_date and file_date and page_date != file_date:
        raise RuntimeError("NSE bond list date disagrees with its filename (%s vs %s)"
                           % (page_date, file_date))
    out = page_date or file_date
    if not out:
        raise RuntimeError("NSE bond list carries no readable date")
    return out


def _nse_columns(doc):
    """Column x positions, read off the header the document prints itself."""
    xs = []
    for pno in range(doc.page_count):
        for w in doc[pno].get_text("words"):
            if w[4] in _NSE_HDR_WORDS and w[1] < 95:
                xs.append(w[0])
        if xs:
            break
    uniq = []
    for x in sorted(xs):
        if not uniq or x - uniq[-1] > 6.0:
            uniq.append(x)
    if len(uniq) != len(_NSE_COLS):
        raise RuntimeError("NSE bond list header has %d columns, expected %d"
                           % (len(uniq), len(_NSE_COLS)))
    return list(zip(uniq, _NSE_COLS))


def _nse_cell(cols, x):
    """A figure belongs to the last column that starts at or before it: the
    numbers are right aligned, so each sits just right of its own heading."""
    found = None
    for cx, name in cols:
        if x >= cx - 6.0:
            found = name
        else:
            break
    return found


# The board's own section headings. A row means nothing without the heading it
# sits under: the same bond appears again lower down as a repo trade, at a
# different rate, and reading that rate as the bond's yield would be wrong.
_NSE_SEC_SOV = re.compile(
    r"^(THREE|FIVE|TEN|FIFTEEN|TWENTY FIVE|TWENTY|THIRTY) YEAR BONDS?$", re.I)
_NSE_SEC_IFB = re.compile(r"^INFRASTRUCTURE BONDS$", re.I)
_NSE_SEC_REPO = re.compile(r"SELL\s*/\s*BUY\s*BACK", re.I)
_NSE_SEC_CORP = re.compile(r"^CORPORATE BONDS$", re.I)
_NSE_SEC_SUST = re.compile(r"^SUSTAINABLE FINANCE BONDS$", re.I)
_NSE_ANY_SEC = re.compile(r"^((THREE|FIVE|TEN|FIFTEEN|TWENTY FIVE|TWENTY|THIRTY) YEAR BONDS?"
                          r"|INFRASTRUCTURE BONDS|CORPORATE BONDS|SUSTAINABLE FINANCE BONDS"
                          r"|BONDS LISTED.*|.*SELL\s*/\s*BUY\s*BACK.*)$", re.I)


def _nse_board_rows(doc, cols):
    """Walk the whole price list in reading order and hand back every priced row
    with the section it belongs to.

    Sections run across page breaks: the repo table starts on page one and
    carries on over page two, so a per-page reading would take its continuation
    rows for instruments. The section is therefore tracked document-wide."""
    section = None
    for pno in range(doc.page_count):
        words = doc[pno].get_text("words")
        groups, anchors = [], []
        # cluster into the rows a reader sees: the coupon column is typeset a
        # fraction of a point below the rest of its own row, so rounding the
        # position splits the coupon off and the bond silently loses its rate
        for w in sorted(words, key=lambda w: (w[1], w[0])):
            if anchors and w[1] - anchors[-1] <= 2.0:
                groups[-1][1].append(w)
            else:
                anchors.append(w[1])
                groups.append((w[1], [w]))
        prev_left = ""
        for _, ws in groups:
            left = " ".join(x[4] for x in sorted([x for x in ws if x[0] < 120.0],
                                                 key=lambda x: x[0])).strip()
            rec = {}
            for w in ws:
                if w[0] < 120.0:
                    continue
                c = _nse_cell(cols, w[0])
                if c:
                    rec[c] = (rec.get(c, "") + " " + w[4]).strip()

            head = left.upper().strip()
            if _NSE_SEC_SOV.match(head):
                section = "sovereign"
            elif _NSE_SEC_IFB.match(head):
                section = "infrastructure"
            elif _NSE_SEC_REPO.search(head):
                section = "repo"
            elif _NSE_SEC_CORP.match(head):
                section = "corporate"
            elif _NSE_SEC_SUST.match(head):
                section = "sustainable"

            isin = rec.get("isin", "")
            if re.fullmatch(r"KE\d{10}", isin):
                yield section, left, prev_left, rec
            elif left and not rec:
                prev_left = left


def _nse_num(s):
    """A board figure. The thousands separators are the board's, not a decimal."""
    return fnum(str(s or "").replace(",", ""))


def _nse_build(section, code, name, recs, asof, url):
    """One bond from however many rows the board gave it.

    The government sections print one row per trade, not one per bond: a single
    infrastructure bond traded seven times in a day across more than two points
    of yield. The rows are ordered by yield rather than by time, so neither the
    first nor the last is the closing trade, and picking one would be choosing
    an extreme and calling it the price. They are combined by value traded,
    which is what a day's yield on a bond means, and the spread is reported
    rather than hidden behind the average."""
    rec = recs[0]
    issue = _nse_date(rec.get("issue", ""))
    mat = _nse_date(rec.get("maturity", ""))
    floating = "VARIABLE" in (rec.get("coupon_type", "") or "").upper()
    coupon = None if floating else _nse_num(rec.get("coupon_rate"))

    trades = []
    for r in recs:
        y = _nse_num(r.get("traded_yield"))
        v = _nse_num(r.get("value_traded"))
        px = _nse_num(r.get("clean"))
        if y is not None:
            trades.append((y, px, v if (v and v > 0) else None))

    notes = ["the exchange's own board for %s" % asof.isoformat()]
    if section == "sustainable":
        notes.append("listed under the board's sustainable finance section")
    if section == "infrastructure":
        notes.append("an infrastructure bond: the interest is tax exempt in Kenya, so "
                     "this yield is not comparable like for like with a taxed one")
    if floating:
        notes.append("the coupon floats (%s), so there is no fixed rate to show"
                     % (rec.get("coupon_rate") or "formula not printed"))

    yld = price = None
    if trades:
        weights = [v for _, _, v in trades]
        if len(trades) > 1 and all(w for w in weights):
            tv = sum(weights)
            yld = sum(y * v for y, _, v in trades) / tv
            pxs = [(px, v) for _, px, v in trades if px is not None]
            price = (sum(px * v for px, v in pxs) / sum(v for _, v in pxs)) if pxs else None
            lo, hi = min(y for y, _, _ in trades), max(y for y, _, _ in trades)
            notes.append("%d trades on the day, weighted by value; they ran from %.4g%% "
                         "to %.4g%% and this is the weighted yield, not a single trade"
                         % (len(trades), lo, hi))
        else:
            yld, px0, _ = trades[0]
            price = px0
            if len(trades) > 1:
                notes.append("%d trades on the day, but the board prints no value for "
                             "every one, so they cannot be weighted; the first is shown"
                             % len(trades))
    else:
        prev_px = _nse_num(rec.get("previous"))
        if prev_px is not None:
            price = prev_px
            notes.append("it did not trade on this board, so the price is the last one "
                         "printed for it and the yield is left empty rather than computed "
                         "from a stale price")
        else:
            notes.append("it is listed but carries no price on this board, so none is shown")

    return row(
        exchange="NSE", currency="KES",
        instrument=name or code, symbol=rec.get("isin", ""),
        type="corporate" if section in ("corporate", "sustainable") else "sovereign",
        tenor=_nse_tenor(issue, mat), coupon=coupon, maturity=iso(mat),
        yld=yld, price=price, asOf=asof.isoformat(),
        source=NSE_CORP_SRC if section in ("corporate", "sustainable") else NSE_TSY_SRC,
        source_url=url, reason="; ".join(notes))


def _nse_board(keep):
    """Rows from the exchange's daily bond price list, for the wanted sections."""
    try:
        import fitz  # PyMuPDF: the board is a PDF, and its columns matter
    except ImportError as e:
        raise RuntimeError("PyMuPDF is needed to read the NSE bond price list") from e

    url = _nse_bond_pdf_url()
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        blob = r.read()
    doc = fitz.open(stream=blob, filetype="pdf")
    asof = _nse_pdf_asof(url, doc)
    cols = _nse_columns(doc)

    order, grouped = [], {}
    for section, code, name, rec in _nse_board_rows(doc, cols):
        if section not in keep:
            continue
        # A government line carries its own issue number on the figures row, so
        # the line above it is the section heading, not a name. A corporate note
        # carries its name there. Taking the heading would title every bond
        # "TEN YEAR BONDS".
        if _NSE_ANY_SEC.match((name or "").upper().strip()):
            name = ""
        key = (section, rec.get("isin", ""))
        if key not in grouped:
            grouped[key] = (code, name, [])
            order.append(key)
        grouped[key][2].append(rec)

    out = []
    for key in order:
        code, name, recs = grouped[key]
        out.append(_nse_build(key[0], code, name, recs, asof, url))
    return out


def fetch_nse_corporate():
    """Every corporate note on the exchange's board, with its own terms.

    Two sections carry corporates, "CORPORATE BONDS" and "SUSTAINABLE FINANCE
    BONDS"; both are taken, and the section is recorded so a sustainability note
    is not quietly presented as an ordinary one."""
    return _nse_board(("corporate", "sustainable"))


def fetch_nse_treasury():
    """Listed government paper, priced by the market rather than at auction.

    The CBK source above gives the yield struck when a bond was issued or
    reopened, which for an older line is years stale. This is the same bond as
    the market prices it today.

    The repo table is deliberately left out. Its rows are single sell/buy back
    transactions, not instruments: the same bond appears in it more than once,
    at a different rate each time, and that rate prices a financing trade rather
    than the bond."""
    return _nse_board(("sovereign", "infrastructure"))


def _nse_date(s):
    s = (s or "").strip()
    m = re.fullmatch(r"(\d{1,2})-([A-Za-z]{3})-(\d{2})", s)
    if not m:
        return None
    try:
        return datetime.datetime.strptime(
            "%s %s 20%s" % (m.group(2), m.group(1), m.group(3)), "%b %d %Y").date()
    except ValueError:
        return None


def _nse_tenor(issue, mat):
    if not issue or not mat:
        return ""
    years = (mat - issue).days / 365.25
    return "%dy" % round(years) if years >= 1 else ""


# ================================================================== NIGERIA
CBN_NTB_URL = "https://www.cbn.gov.ng/api/GetAllSecuritiesNTB"
CBN_FGN_URL = "https://www.cbn.gov.ng/api/GetAllSecuritiesFGNBond"
CBN_NTB_SRC = "Central Bank of Nigeria - Government Securities (NTB primary market)"


def _cbn_parse_auction_date(s):
    try:
        return datetime.datetime.strptime(s, "%B-%d-%Y").date()
    except ValueError:
        return None


def fetch_cbn_ntb():
    """Latest primary-market NTB auction per tenor, dated. Marginal rate = the
    clearing rate; trueYield is published as 0.0000 (not populated) so it is
    recorded as absent, never as a zero."""
    data = json.loads(http_get(CBN_NTB_URL))
    latest = {}
    for r in data:
        if str(r.get("auction", "")).lower() != "primary market":
            continue
        d = _cbn_parse_auction_date(r.get("auctionDate", ""))
        if not d:
            continue
        tenor = str(r.get("tenor", "")).strip()
        key = re.sub(r"[^0-9]", "", tenor)
        if key not in ("91", "182", "364"):
            continue
        cur = latest.get(key)
        if cur is None or d > cur[0]:
            latest[key] = (d, r)
    out = []
    for key in ("91", "182", "364"):
        if key not in latest:
            continue
        d, r = latest[key]
        mat = _cbn_parse_auction_date(r.get("maturityDate", ""))
        nm = "%s-day NTB" % key
        tr = fnum(r.get("trueYield"))
        reason = ("CBN publishes trueYield as 0.0000 for this row, which is a blank "
                  "not a zero, so it is recorded as absent") if (tr in (0, 0.0)) else ""
        out.append(row(
            exchange="NGX", currency="NGN", instrument=nm, symbol="", type="sovereign",
            tenor="%sd" % key, yld=fnum(r.get("rate")), maturity=iso(mat),
            asOf=iso(d), source=CBN_NTB_SRC, source_url=CBN_NTB_URL, reason=reason))
    return out


def fetch_cbn_fgnbond_finding():
    """Report (do not source) the FGN bond feed: fetch it and note its newest
    auction date so the caller can record why no dated FGN bond rows ship."""
    try:
        data = json.loads(http_get(CBN_FGN_URL))
    except Exception as e:  # noqa: BLE001
        return "CBN FGN bond feed unreachable: %s" % str(e)[:120]
    ds = [(_cbn_parse_auction_date(r.get("auctionDate", "")), r) for r in data]
    ds = [(d, r) for d, r in ds if d]
    if not ds:
        return "CBN FGN bond feed returned no dated rows"
    d, r = max(ds, key=lambda t: t[0])
    return ("CBN FGN bond feed (GetAllSecuritiesFGNBond) newest auction is %s "
            "(%s-day), so the feed does not carry current FGN bond yields" %
            (d.isoformat(), re.sub(r"[^0-9]", "", str(r.get("tenor", "")))))


# ================================================================== EGYPT
CBE_BILLS_URL = "https://www.cbe.org.eg/en/auctions/egp-t-bills"
CBE_TBOND_URL = "https://www.cbe.org.eg/en/auctions/egp-t-bonds-fixed-coupon"
CBE_SUKUK_URL = "https://www.cbe.org.eg/en/auctions/egp-fixed-sukuk"
CBE_BILLS_SRC = "Central Bank of Egypt - EGP Treasury Bill auction results"
CBE_TBOND_SRC = "Central Bank of Egypt - EGP Treasury Fixed Coupon Bond auction results"
CBE_SUKUK_SRC = "Central Bank of Egypt - EGP Fixed Sukuk auction results"

# labels present in the CBE results block, longest first so splitting is exact
_CBE_LABELS = [
    "Weighted Avg. Yield (%)", "Weighted Avg. Rate(%)",
    "Accepted Bids Nominal Value (EGP)", "Submitted Bids Nominal Value (EGP)",
    "Required Amount (EGP)", "Number of Bids", "Min. Yield (%)", "Max. Yield (%)",
    "Coupon Frequency", "Return Frequency", "Type (New / Reopening)",
    "Original Issue Date", "Maturity Date", "Issue Date", "Auction Date",
    "Tenor (Years)", "Tenor (days)", "Coupon Rate (%)", "Return (%)", "ISIN",
]


def _cbe_label_values(seg, label):
    """Return the whitespace-split tokens immediately after `label` up to the
    next known label."""
    i = seg.find(label)
    if i < 0:
        return []
    rest = seg[i + len(label):]
    cut = len(rest)
    for lb in _CBE_LABELS:
        j = rest.find(lb)
        if 0 < j < cut:
            cut = j
    return rest[:cut].split()


def _cbe_results_block(t):
    i = t.find("Results")
    if i < 0:
        return ""
    block = t[i:i + 2200]
    j = block.find("View Historical Data")
    return block[:j] if j > 0 else block


def _cbe_date(s):
    m = re.match(r"(\d{2})/(\d{2})/(\d{4})", s or "")
    if not m:
        return ""
    dd, mm, yy = m.groups()
    try:
        return datetime.date(int(yy), int(mm), int(dd)).isoformat()
    except ValueError:
        return ""


def fetch_cbe_bills():
    t = text_of(http_get(CBE_BILLS_URL))
    seg = _cbe_results_block(t)
    if not seg:
        return []
    tenors = _cbe_label_values(seg, "Tenor (days)")
    a_dates = _cbe_label_values(seg, "Auction Date")
    i_dates = _cbe_label_values(seg, "Issue Date")
    m_dates = _cbe_label_values(seg, "Maturity Date")
    isins = _cbe_label_values(seg, "ISIN")
    # the accepted section is the second half; split on "Accepted Bids"
    apos = seg.find("Accepted Bids")
    acc = seg[apos:] if apos > 0 else seg
    wy = _cbe_label_values(acc, "Weighted Avg. Yield (%)")
    out = []
    for k, tenor in enumerate(tenors):
        if not re.match(r"\d+$", tenor):
            continue
        y = fnum(wy[k]) if k < len(wy) else None
        out.append(row(
            exchange="EGX", currency="EGP", instrument="%s-day T-bill" % tenor,
            symbol=isins[k] if k < len(isins) else "", type="sovereign",
            tenor="%sd" % tenor, yld=y,
            maturity=_cbe_date(m_dates[k]) if k < len(m_dates) else "",
            asOf=_cbe_date(a_dates[k]) if k < len(a_dates) else "",
            source=CBE_BILLS_SRC, source_url=CBE_BILLS_URL,
            reason="yield is the accepted weighted average from the CBE auction result"))
    return out


def _cbe_single_auction(url, src, kind):
    """CBE T-bonds fixed coupon / sukuk results: one instrument per page, with a
    coupon rate (bonds) or return (sukuk), dated by auction date."""
    t = text_of(http_get(url))
    seg = _cbe_results_block(t)
    if not seg:
        return []
    tenor = (_cbe_label_values(seg, "Tenor (Years)") or [""])[0]
    a_date = (_cbe_label_values(seg, "Auction Date") or [""])[0]
    m_date = (_cbe_label_values(seg, "Maturity Date") or [""])[0]
    isin = (_cbe_label_values(seg, "ISIN") or [""])[0]
    apos = seg.find("Accepted Bids")
    acc = seg[apos:] if apos > 0 else seg
    wy = _cbe_label_values(acc, "Weighted Avg. Yield (%)")
    coupon = _cbe_label_values(seg, "Coupon Rate (%)") or _cbe_label_values(seg, "Return (%)")
    name = ("%s-year T-bond (fixed coupon)" % tenor) if kind == "bond" else \
           ("%s-year sovereign sukuk (fixed)" % tenor)
    return [row(
        exchange="EGX", currency="EGP", instrument=name, symbol=isin, type="sovereign",
        tenor="%sy" % tenor, coupon=fnum(coupon[0]) if coupon else None,
        maturity=_cbe_date(m_date), yld=fnum(wy[0]) if wy else None,
        asOf=_cbe_date(a_date), source=src, source_url=url,
        reason="coupon and yield as fixed at the CBE auction result")]


def fetch_cbe_bonds():
    return _cbe_single_auction(CBE_TBOND_URL, CBE_TBOND_SRC, "bond")


def fetch_cbe_sukuk():
    return _cbe_single_auction(CBE_SUKUK_URL, CBE_SUKUK_SRC, "sukuk")


# ================================================= worldgovernmentbonds curve
WGB_MAIN = "https://www.worldgovernmentbonds.com/wp-json/country/v1/main"
WGB_ORIGIN = "https://www.worldgovernmentbonds.com"
WGB_COUNTRIES = {
    # slug: (symbol, country, exchange, currency)
    "south-africa": ("28", "South Africa", "JSE", "ZAR"),
    "nigeria": ("66", "Nigeria", "NGX", "NGN"),
    "egypt": ("30", "Egypt", "EGX", "EGP"),
    "kenya": ("43", "Kenya", "NSE", "KES"),
}
WGB_SRC = "worldgovernmentbonds.com - sovereign yield curve (constant maturity)"


# ============================================== NIGERIA, THE EXCHANGE'S BOARD
# The CBN source above is the primary market: what the government sold at
# auction. This is the secondary board, the debt actually listed in Lagos, and
# it is the only place the Nigerian corporate and state paper appears at all.
NGX_BOND_URL = "https://doclib.ngxgroup.com/REST/api/issuers/bonddirectory"
NGX_BOND_SRC = "Nigerian Exchange - listed bond directory"
NGX_BOND_REF = "https://ngxgroup.com/exchange/trade/debt/listed-bonds/"

# A eurobond is by definition issued in a currency that is not the issuer's own,
# and Nigeria's are dollar paper. The coupons say so without being asked: these
# run from six and a half to nine and a quarter where the naira lines run
# fifteen to seventeen. Tagging them NGN would put a dollar price in a naira
# column.
NGX_BOND_KIND = {
    "FGN BONDS": ("sovereign", "NGN", ""),
    "FGN SUKUK BONDS": ("sovereign", "NGN", "a sovereign sukuk"),
    "FGN EURO BONDS": ("sovereign", "USD",
                       "a eurobond: it is issued in dollars, not naira, so its "
                       "price and coupon are dollar figures"),
    "STATE AND GOVERNMENT BONDS": ("sovereign", "NGN",
                                   "a state government issue, not federal paper"),
    "CORPORATE BONDS": ("corporate", "NGN", ""),
    "CORPORATE BONDS (SECURIZATION)": ("corporate", "NGN", "a securitised issue"),
    "GREEN BONDS": ("corporate", "NGN", "listed as a green bond"),
    "SUPRA-NATIONAL BONDS": ("sovereign", "NGN", "a supranational issue"),
    "FGN SAVINGS BONDS": ("sovereign", "NGN", "a retail savings bond"),
    "FGN DIASPORA BONDS": ("sovereign", "USD", "a diaspora bond, issued in dollars"),
}


def _ngx_dt(s):
    s = str(s or "")[:10]
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def fetch_ngx_bonds():
    """Every bond listed in Lagos, with its own terms.

    Two things in this feed will publish fiction if taken at face value.

    The price is quoted per thousand of face where the rest of this file, and
    the convention, is per hundred. The record proves it against itself: its
    current value is exactly ten times its previous price on every line, and the
    exchange's own ticker publishes the per hundred figure. The per hundred
    field is used, so a Nigerian bond stands beside a Kenyan one on the same
    scale.

    And twenty seven of the thirty nine sit at exactly par with no volume, no
    turnover, no change and no high or low recorded anywhere in the row. That is
    the field's default, not a day on which the market agreed the bond was worth
    its face. Those carry no price at all rather than a hundred that nobody
    paid."""
    raw = http_get(NGX_BOND_URL, timeout=60)
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise RuntimeError("NGX bond directory did not return JSON") from e
    if not isinstance(data, list):
        data = data.get("value") or data.get("data") or []

    out = []
    for r in data:
        isin = str(r.get("ISIN") or "").strip()
        name = str(r.get("Description") or r.get("Name") or "").strip()
        if not isin or not name:
            continue
        kind, ccy, note = NGX_BOND_KIND.get(
            str(r.get("BondType") or "").strip().upper(), ("sovereign", "NGN", ""))
        issue, mat = _ngx_dt(r.get("IssueDate")), _ngx_dt(r.get("MaturityDate"))

        px = fnum(r.get("PREV_PRICE"))
        vol = fnum(r.get("VOLUME")) or 0
        turn = fnum(r.get("TURNOVER_VALUE")) or 0
        chg = fnum(r.get("Change_Value")) or 0
        notes = ["the exchange's listed bond directory"]
        if note:
            notes.append(note)
        if px is not None and px == 100.0 and not vol and not turn and not chg:
            px = None
            notes.append("the directory carries it at par with no volume, turnover or "
                         "change recorded, which is the field's default rather than a "
                         "trade, so no price is shown")
        notes.append("the directory publishes no as of date, so this is its latest "
                     "state and not a figure for a stated day")

        out.append(row(
            exchange="NGX", currency=ccy, instrument=name, symbol=isin, type=kind,
            tenor=_nse_tenor(issue, mat), coupon=fnum(r.get("Coupon")),
            maturity=iso(mat), yld=fnum(r.get("YIELD")), price=px,
            asOf="", undated=True,
            source=NGX_BOND_SRC, source_url=NGX_BOND_REF,
            reason="; ".join(notes)))
    return out


def _wgb_post(sym, slug, name):
    payload = {"GLOBALVAR": {
        "JS_VARIABLE": "jsGlobalVars", "FUNCTION": "Country", "DOMESTIC": True,
        "ENDPOINT": WGB_ORIGIN + "/wp-json/country/v1/historical",
        "DATE_RIF": "2099-12-31", "OBJ": None,
        "COUNTRY1": {"SYMBOL": sym, "PAESE": name, "PAESE_UPPERCASE": name.upper(),
                     "BANDIERA": slug[:2], "URL_PAGE": slug},
        "COUNTRY2": None, "OBJ1": None, "OBJ2": None}}
    return http_post_json(WGB_MAIN, payload,
                          headers={"Origin": WGB_ORIGIN,
                                   "Referer": WGB_ORIGIN + "/country/" + slug + "/"})


_MONTH_ABBR = {m[:3]: i + 1 for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"])}


def _wgb_date(desc):
    # desc like "10 October 2026"
    m = re.match(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", desc or "")
    if not m:
        return ""
    mon = _MONTH_ABBR.get(m.group(2)[:3])
    if not mon:
        return ""
    try:
        return datetime.date(int(m.group(3)), mon, int(m.group(1))).isoformat()
    except ValueError:
        return ""


def _tenor_short(maturity):
    m = re.match(r"(\d+(?:\.\d+)?)\s*(months?|years?)", maturity or "", re.I)
    if not m:
        return (maturity or "").replace(" ", "")
    unit = "m" if m.group(2).lower().startswith("month") else "y"
    return "%s%s" % (m.group(1), unit)


def _wgb_curve_rows(html, asof):
    rows = re.findall(r"<tr[\s\S]*?</tr>", html, re.I)
    out = []
    for r in rows:
        cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip()
                 for c in re.findall(r"<td[\s\S]*?</td>", r, re.I)]
        cells = [c for c in cells if c]
        if len(cells) >= 2 and re.match(r"\d+(?:\.\d+)?\s*(months?|years?)$",
                                        cells[0], re.I) and re.match(r"[0-9.]+%$", cells[1]):
            out.append((cells[0], cells[1]))
    return out


def fetch_wgb_all():
    result = {}
    for slug, (sym, name, ex, ccy) in WGB_COUNTRIES.items():
        try:
            d = _wgb_post(sym, slug, name)
        except Exception as e:  # noqa: BLE001
            result[(ex, ccy)] = (None, "worldgovernmentbonds.com unreachable: %s" % str(e)[:120])
            continue
        asof = _wgb_date(d.get("lastDataValDesc", ""))
        curve = _wgb_curve_rows(d.get("mainTable", ""), asof)
        rows = []
        for maturity, ytxt in curve:
            y = fnum(ytxt.rstrip("%"))
            rows.append(row(
                exchange=ex, currency=ccy,
                instrument="%s sovereign %s (constant maturity)" % (name, maturity),
                symbol="", type="sovereign", tenor=_tenor_short(maturity),
                yld=y, maturity="", asOf=asof, source=WGB_SRC, source_url=WGB_MAIN,
                reason=("constant-maturity benchmark point, not a specific bond "
                        "issue; source publishes no maturity date for it")))
        result[(ex, ccy)] = (rows, "")
    return result


# ==================================================== merge & compose output
def load_existing():
    try:
        with open(OUT, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    ex_rows = []
    if isinstance(data, dict) and isinstance(data.get("rows"), list):
        ex_rows = [r for r in data["rows"] if isinstance(r, dict)]
    elif isinstance(data, dict) and isinstance(data.get("countries"), list):
        iso2ex = {"KE": "NSE", "NG": "NGX", "ZA": "JSE", "EG": "EGX"}
        ccy = {"NSE": "KES", "NGX": "NGN", "JSE": "ZAR", "EGX": "EGP"}
        for c in data["countries"]:
            ex = iso2ex.get(str(c.get("iso", "")).upper())
            for i in (c.get("instruments") or []):
                ex_rows.append({
                    "exchange": ex, "currency": ccy.get(ex, ""),
                    "instrument": i.get("name", ""), "type": "sovereign",
                    "tenor": i.get("tenor", ""), "coupon": i.get("coupon"),
                    "maturity": i.get("maturity", ""), "yield": i.get("yield"),
                    "price": i.get("price"), "asOf": i.get("as_of", ""),
                    "source": c.get("source", ""), "source_url": c.get("source_url", ""),
                    "status": "curated", "undated": not i.get("as_of"),
                    "reason": i.get("reason", ""),
                })
    elif isinstance(data, list):
        ex_rows = [r for r in data if isinstance(r, dict)]
    return ex_rows


def identity(r):
    """What makes two rows the same instrument.

    An ISIN names a security; a label does not. The central bank writes one bond
    "FXD3/2019/015 (15y)" and the exchange writes it "FXD3/2019/15Yr", so keying
    on the label alone put the same bond on the board twice, once at the yield
    struck at its auction and once at the yield it traded at today. On one line
    that was fourteen point three against twelve point three, both current, two
    years apart in age and contradicting each other. Where a row carries an
    ISIN, that is the identity, and the newly sourced row replaces the old."""
    ex = str(r.get("exchange", "")).upper()
    sym = str(r.get("symbol") or "").strip().upper()
    if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", sym):
        return (ex, sym)
    return (ex, norm(r.get("instrument", "")))


# specific, named reasons for the curated instruments no free source re-confirms
_KNOWN_UNCONFIRMED = {
    ("NGX", "fgn 2033 bond"):
        "no free current FGN bond yield is reachable: the CBN FGN bond "
        "primary-market JSON ends at the 2023-06-19 auction and "
        "worldgovernmentbonds.com publishes only a constant-maturity curve",
    ("JSE", "r186 2026"):
        "JSE debt-market pages return HTTP 403 to automation and SARB "
        "statistics render client-side only; no free source publishes this "
        "R-bond's price or yield",
    ("JSE", "r2032"):
        "JSE debt-market pages return HTTP 403 to automation and SARB "
        "statistics render client-side only; no free source publishes this "
        "R-bond's price or yield",
    ("JSE", "r2048"):
        "JSE debt-market pages return HTTP 403 to automation and SARB "
        "statistics render client-side only; no free source publishes this "
        "R-bond's price or yield",
    ("EGX", "364 day t bill"):
        "CBE auctions 91/182/273/357-day T-bills; there is no 364-day CBE "
        "tenor, so this curated tenor cannot be confirmed",
}


def merge(new_rows, sources_ok, blocked=None):
    """new source rows win; existing rows not re-sourced are carried forward.
    Never drops an instrument. Per-exchange source failure leaves that
    exchange's existing rows untouched (no false downgrade on a transient error).

    A source behind a bot wall is the exception. That protection assumes the
    failure is a blip worth waiting out, and a wall is not: it will refuse the
    next run too. Carrying those rows on as "sourced" lets a figure keep a
    present tense it has not earned, which on the Kenyan bills meant a rate
    with no date on it at all describing itself as sourced while nothing had
    reached the publisher in months. They are still carried, because a known
    old figure beats an empty column, but they say what they are."""
    existing = load_existing()
    by_id = {}
    for r in new_rows:
        by_id[identity(r)] = r

    out = []
    seen = set()
    for r in new_rows:
        out.append(r)
        seen.add(identity(r))

    for e in existing:
        k = identity(e)
        if k in seen:
            continue  # confirmed & replaced by the sourced row
        ex = str(e.get("exchange", "")).upper()
        was_sourced = str(e.get("status", "")) in ("sourced", "confirmed")
        wall = (blocked or {}).get(ex)
        if wall and was_sourced:
            held = dict(e)
            held["status"] = "unconfirmed"
            held["reason"] = (
                "not re-read this run: %s. Bot protection is not worked around here, "
                "so this figure stands as last published and should be read by its "
                "own date%s" % (wall, "" if e.get("asOf") else
                                ", which this source does not print"))
            out.append(held)
            seen.add(k)
            continue
        if not sources_ok.get(ex, True) and was_sourced:
            # that exchange's source failed this run - carry its rows untouched
            out.append(e)
            seen.add(k)
            continue
        carried = dict(e)
        carried["status"] = "unconfirmed"
        if not carried.get("reason"):
            carried["reason"] = _KNOWN_UNCONFIRMED.get(k) or (
                "no free recurring source reachable for this instrument confirmed "
                "it; carried from the prior curated board and left unconfirmed")
        # collapse a legacy absent-value into null, never zero
        if carried.get("yield") in ("", None) and not isinstance(carried.get("yield"), (int, float)):
            carried["yield"] = None
        out.append(carried)
        seen.add(k)
    return out


def legacy_countries(rows):
    """Build the legacy countries[] view (sovereign only) from the rich rows,
    so the /api/bonds handler and the bot's curve() keep working unchanged."""
    order = [("KE", "NSE", "Kenya"), ("NG", "NGX", "Nigeria"),
             ("ZA", "JSE", "South Africa"), ("EG", "EGX", "Egypt")]
    ccy = {"NSE": "KES", "NGX": "NGN", "JSE": "ZAR", "EGX": "EGP"}
    by_ex = {}
    for r in rows:
        if r.get("type") != "sovereign":
            continue
        by_ex.setdefault(r.get("exchange"), []).append(r)
    countries = []
    for iso_code, ex, name in order:
        insts = by_ex.get(ex, [])
        if not insts:
            continue
        srcs = {}
        for r in insts:
            if r.get("source"):
                srcs[r["source"]] = r.get("source_url", "")
        inst_out = []
        for r in insts:
            days = None
            if r.get("asOf"):
                try:
                    days = (TODAY - datetime.date.fromisoformat(r["asOf"])).days
                except ValueError:
                    days = None
            inst_out.append({
                "name": r.get("instrument"),
                "tenor": r.get("tenor"),
                "yield": r.get("yield"),
                "coupon": r.get("coupon"),
                "maturity": r.get("maturity"),
                "as_of": r.get("asOf") or None,
                "freshness": ("date unknown / not published" if days is None
                              else ("today" if days <= 0 else "%d days ago" % days)),
                "stale": (days is not None and days >= 14) or r.get("status") == "unconfirmed",
                "source_url": r.get("source_url", ""),
                "status": r.get("status"),
            })
        countries.append({
            "iso": iso_code, "country": name,
            "source": "; ".join(sorted(srcs.keys())) or "not stated",
            "source_url": (sorted(srcs.items(), key=lambda kv: kv[0])[0][1]
                           if srcs else ""),
            "instruments": inst_out,
        })
    return countries


def main():
    sources_ok = {}
    blocked = {}          # exchange -> the wall its publisher put up
    findings = []
    new_rows = []

    def step(ex, label, fn):
        try:
            got = fn()
            sources_ok[ex] = True
            print("  %-4s %-34s %d row(s)" % (ex, label, len(got)), flush=True)
            return got
        except SourceBlocked as e:
            sources_ok[ex] = False
            blocked[ex] = str(e)
            findings.append("%s %s is behind bot protection: %s. Not worked around; "
                            "its rows stand as last published" % (ex, label, str(e)[:120]))
            print("  %-4s %-34s BLOCKED: %s" % (ex, label, str(e)[:110]), flush=True)
            return []
        except Exception as e:  # noqa: BLE001
            sources_ok[ex] = False
            findings.append("%s %s source failed this run: %s" % (ex, label, str(e)[:160]))
            print("  %-4s %-34s FAILED: %s" % (ex, label, str(e)[:120]), flush=True)
            return []

    # Kenya - both sources must succeed to keep the exchange "ok"; track jointly
    kb = step("NSE", "CBK Treasury Bills", fetch_cbk_bills)
    new_rows += kb
    try:
        kbond = fetch_cbk_bonds()
        print("  NSE  CBK Treasury Bonds                %d row(s)" % len(kbond), flush=True)
    except SourceBlocked as e:
        kbond = []
        blocked["NSE"] = str(e)
        findings.append("NSE CBK Treasury Bonds is behind bot protection: %s. Not "
                        "worked around; its rows stand as last published" % str(e)[:120])
        print("  NSE  CBK Treasury Bonds                BLOCKED: %s" % str(e)[:110], flush=True)
    except Exception as e:  # noqa: BLE001
        kbond = []
        findings.append("NSE CBK Treasury Bonds source failed this run: %s" % str(e)[:160])
    new_rows += kbond
    sources_ok["NSE"] = bool(kb or kbond)

    # The corporate board is a separate source and is kept out of the exchange's
    # ok flag on purpose: the treasury sources decide whether NSE's existing rows
    # are carried untouched, and a corporate PDF that failed to parse must not be
    # able to mark the government curve unconfirmed. Its own rows fall back to
    # the carry-forward path, which labels them unconfirmed and says why.
    try:
        kcorp = fetch_nse_corporate()
        print("  NSE  NSE corporate bond board            %d row(s)" % len(kcorp), flush=True)
        new_rows += kcorp
    except Exception as e:  # noqa: BLE001
        findings.append("NSE corporate bond board source failed this run: %s" % str(e)[:160])
        print("  NSE  NSE corporate bond board            FAILED: %s" % str(e)[:110], flush=True)

    # The same price list carries the listed government paper. The CBK table
    # above gives the yield struck when a bond was issued or reopened, which on
    # an older line is years old; this is the same bond as the market prices it
    # today. Where both describe one ISIN the auction row is dropped rather than
    # carried alongside, because two rows for one bond at two yields is not a
    # fuller board, it is a board that contradicts itself.
    try:
        ktsy = fetch_nse_treasury()
        priced = {r["symbol"] for r in ktsy if r.get("symbol")}
        superseded = [r for r in new_rows
                      if str(r.get("exchange")) == "NSE" and r.get("symbol") in priced]
        if superseded:
            new_rows = [r for r in new_rows if r not in superseded]
            findings.append(
                "NSE: %d CBK auction row(s) superseded by the exchange's dated price "
                "list for the same ISIN (auction yield replaced by the traded one)"
                % len(superseded))
        new_rows += ktsy
        print("  NSE  NSE government bond board           %d row(s)%s" % (
            len(ktsy), (" (%d auction row(s) superseded)" % len(superseded)) if superseded else ""),
            flush=True)
    except Exception as e:  # noqa: BLE001
        findings.append("NSE government bond board source failed this run: %s" % str(e)[:160])
        print("  NSE  NSE government bond board           FAILED: %s" % str(e)[:110], flush=True)

    new_rows += step("NGX", "CBN NTB (JSON)", fetch_cbn_ntb)
    new_rows += step("NGX", "NGX listed bond directory", fetch_ngx_bonds)
    try:
        findings.append(fetch_cbn_fgnbond_finding())
    except Exception as e:  # noqa: BLE001
        findings.append("NGX FGN bond feed check failed: %s" % str(e)[:160])

    new_rows += step("EGX", "CBE EGP T-Bills", fetch_cbe_bills)
    new_rows += step("EGX", "CBE EGP T-Bonds (fixed coupon)", fetch_cbe_bonds)
    new_rows += step("EGX", "CBE EGP Fixed Sukuk", fetch_cbe_sukuk)

    # WGB curve for all four countries
    try:
        wgb = fetch_wgb_all()
    except Exception as e:  # noqa: BLE001
        wgb = {}
        findings.append("worldgovernmentbonds.com curve source failed: %s" % str(e)[:160])
    for (ex, ccy), (rows, err) in wgb.items():
        if rows:
            new_rows += rows
            print("  %-4s %-34s %d curve point(s)" % (ex, "WGB sovereign curve", len(rows)), flush=True)
        elif err:
            findings.append(err)

    rows = merge(new_rows, sources_ok, blocked)

    # order: exchange, sovereign before corporate, by maturity then name
    ex_order = {"NSE": 0, "NGX": 1, "JSE": 2, "EGX": 3}
    rows.sort(key=lambda r: (
        ex_order.get(r.get("exchange"), 9),
        0 if r.get("type") == "sovereign" else 1,
        r.get("maturity") or "9999-99-99",
        norm(r.get("instrument"))))

    dated = [r["asOf"] for r in rows if r.get("asOf")]
    youngest = max(dated) if dated else ""
    oldest = min(dated) if dated else ""
    undated = sum(1 for r in rows if not r.get("asOf"))
    unconfirmed = [r for r in rows if r.get("status") == "unconfirmed"]

    sources_meta = [
        {"exchange": "NSE", "currency": "KES",
         "url": CBK_BILLS_URL,
         "fields": ["tenor", "issue number", "next auction date",
                    "previous average interest rate"],
         "cadence": "weekly (T-bill auctions); the rate row is undated by the source",
         "class": "sovereign bills"},
        {"exchange": "NSE", "currency": "KES",
         "url": CBK_BONDS_URL,
         "fields": ["issue date", "issue no", "ISIN", "tenor", "face value",
                    "maturity date", "coupon rate", "redemption yield"],
         "cadence": "auction-driven (T-bond results table)",
         "class": "sovereign bonds"},
        {"exchange": "NGX", "currency": "NGN",
         "url": CBN_NTB_URL,
         "fields": ["auctionDate", "securityType", "tenor", "maturityDate",
                    "rate", "rateDescription", "rangeBid", "successfulBidRates",
                    "totalSubscription", "totalSuccessful", "amtOffered",
                    "netValue", "trueYield"],
         "cadence": "weekly (NTB auctions) - JSON",
         "class": "sovereign bills"},
        {"exchange": "JSE", "currency": "ZAR",
         "url": WGB_MAIN,
         "fields": ["lastDataValDesc", "mainTable (residual maturity -> yield)"],
         "cadence": "daily (business days)",
         "class": "sovereign curve (constant maturity)"},
        {"exchange": "EGX", "currency": "EGP",
         "url": CBE_BILLS_URL,
         "fields": ["ISIN", "tenor (days)", "auction date", "issue date",
                    "maturity date", "weighted avg yield", "min yield", "max yield"],
         "cadence": "weekly (T-bill auctions)",
         "class": "sovereign bills"},
        {"exchange": "EGX", "currency": "EGP",
         "url": CBE_TBOND_URL,
         "fields": ["ISIN", "tenor (years)", "auction date", "issue date",
                    "maturity date", "coupon rate", "weighted avg yield"],
         "cadence": "auction-driven (T-bond auctions)",
         "class": "sovereign bonds"},
    ]

    note = ("Sourced from free public primary sources per exchange (see sources[]): "
            "CBK Kenya (T-bills/T-bonds), CBN Nigeria (NTB JSON), CBE Egypt "
            "(T-bills/T-bonds/sukuk), plus the worldgovernmentbonds.com constant-maturity "
            "sovereign curve for all four. This is a periodic snapshot dated per row, "
            "not a live feed. Rows the source publishes without a date are marked "
            "undated with the reason. No free source publishing corporate-bond "
            "yields or per-ISIN JSE R-bond prices was reachable, so none is shown "
            "for those; the pre-existing curated instruments that could not be "
            "confirmed are carried forward as unconfirmed.")

    out = {
        "schema": "bonds-rows/v1",
        "generated_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "as_of": youngest or None,
        "oldest_as_of": oldest or None,
        "freshness": {
            "youngest_row": youngest or None,
            "oldest_row": oldest or None,
            "undated_rows": undated,
            "note": ("each row carries its own asOf; rows with asOf null are undated "
                     "because the source publishes no date for that figure"),
        },
        "count": len(rows),
        "rows": rows,
        "countries": legacy_countries(rows),
        "sources": sources_meta,
        "unconfirmed": [{"exchange": r["exchange"], "instrument": r["instrument"],
                         "reason": r.get("reason", "")} for r in unconfirmed],
        "findings": findings,
        "note": note,
    }

    os.makedirs(SD, exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)

    ex_count = {}
    for r in rows:
        ex_count[r["exchange"]] = ex_count.get(r["exchange"], 0) + 1
    print("  wrote %s (%d rows; %s)" % (
        OUT, len(rows),
        ", ".join("%s=%d" % (k, ex_count[k]) for k in sorted(ex_count))), flush=True)
    print("  dated youngest=%s oldest=%s undated=%d unconfirmed=%d" % (
        youngest or "-", oldest or "-", undated, len(unconfirmed)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
