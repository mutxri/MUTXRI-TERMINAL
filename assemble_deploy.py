#!/usr/bin/env python3
"""assemble_deploy.py - build the GitHub Pages deploy folder."""
import os, shutil

BASE = os.path.dirname(os.path.abspath(__file__))
DEPLOY = os.path.join(BASE, "gh_pages_deploy2")

# clean
if os.path.exists(DEPLOY):
    shutil.rmtree(DEPLOY)
os.makedirs(DEPLOY)

# ================= TERMINAL (served at /terminal/) =================
TERM = os.path.join(DEPLOY, "terminal")
os.makedirs(TERM, exist_ok=True)

# index.html (static build) - terminal entry
shutil.copy(os.path.join(BASE, "static_index.html"), os.path.join(TERM, "index.html"))

# tickerfix.js (NaN/404/tape fixes - must ship with the page)
shutil.copy(os.path.join(BASE, "tickerfix.js"), os.path.join(TERM, "tickerfix.js"))

# custom domain declaration for GitHub Pages
with open(os.path.join(DEPLOY, "CNAME"), "w", encoding="utf-8") as _c:
    _c.write("mutxriterminal.com\n")

# documentation page (root-level, linked from landing)
shutil.copy(os.path.join(BASE, "docs.html"), os.path.join(DEPLOY, "docs.html"))
shutil.copy(os.path.join(BASE, "methodology.html"), os.path.join(DEPLOY, "methodology.html"))

# user guide (root-level, linked from the landing nav) + the tour video it embeds.
# The 4K master ships as-is: it is stills and narration, so it compresses to
# about 13 MB - small enough to serve, and it stays sharp on a large display.
shutil.copy(os.path.join(BASE, "guide.html"), os.path.join(DEPLOY, "guide.html"))
_MEDIA = os.path.join(DEPLOY, "media")
os.makedirs(_MEDIA, exist_ok=True)
for _m in ("mx_terminal_tour_4k.mp4", "mx_terminal_tour_poster.jpg",
           "mx_terminal_tour.vtt"):
    _ms = os.path.join(BASE, "media", _m)
    if os.path.exists(_ms):
        shutil.copy(_ms, os.path.join(_MEDIA, _m))
    else:
        print("  WARNING: missing media/" + _m + " - guide video will 404")

# favicon + og:image targets - referenced by index.html and terminal/index.html.
# These lived only in the repo root, so a clean rebuild dropped the favicon
# and the social preview image.
for _logo in ("mutxri_logo.png", "mutxri_logo.svg", "mutxri_logo_256.png", "favicon.ico"):
    _src = os.path.join(BASE, _logo)
    if os.path.exists(_src):
        shutil.copy(_src, os.path.join(DEPLOY, _logo))

# 404 page
if os.path.exists(os.path.join(BASE, "404.html")):
    shutil.copy(os.path.join(BASE, "404.html"), os.path.join(DEPLOY, "404.html"))

# robots + sitemap. These were copied inside the 404 block above, so a build
# without a 404 page would have shipped neither.
shutil.copy(os.path.join(BASE, "robots.txt"), os.path.join(DEPLOY, "robots.txt"))
shutil.copy(os.path.join(BASE, "sitemap.xml"), os.path.join(DEPLOY, "sitemap.xml"))
# llms.txt: the markdown guide for AI crawlers, a separate thing from the sitemap
# (which only lists indexable URLs). Served at the site root, per llmstxt.org.
if os.path.exists(os.path.join(BASE, "llms.txt")):
    shutil.copy(os.path.join(BASE, "llms.txt"), os.path.join(DEPLOY, "llms.txt"))
else:
    print("  WARNING: llms.txt missing from the source tree - not deployed")

# IndexNow key: the protocol requires it served at /<key>.txt (see speed_index.py).
# Public by design - it proves the submitter controls the site, nothing more.
_kf = os.path.join(BASE, "indexnow_key.txt")
if os.path.exists(_kf):
    _k = open(_kf, encoding="utf-8").read().strip()
    if _k:
        with open(os.path.join(DEPLOY, _k + ".txt"), "w", encoding="utf-8") as _o:
            _o.write(_k)

# links hub page
# LINKS.html is an internal scratch page - it names the Atlas cluster and user,
# and was publicly reachable, unlinked and indexable. Not deployed.
# shutil.copy(os.path.join(BASE, "LINKS.html"), os.path.join(DEPLOY, "LINKS.html"))

# legal pages (Google OAuth publishing requires a public privacy policy)
shutil.copy(os.path.join(BASE, "privacy.html"), os.path.join(DEPLOY, "privacy.html"))
shutil.copy(os.path.join(BASE, "terms.html"), os.path.join(DEPLOY, "terms.html"))

# panels (static heatmap + static screener + the shell's other panels for completeness)
os.makedirs(os.path.join(TERM, "features", "panels"), exist_ok=True)
# build the static heatmap from the LIVE panel source: remap /api/heatmap ->
# static_data/heatmap_X.json so the deployed heatmap shows the real snapshot
# (with sector drill-down) instead of falling back to SAMPLE data.
with open(os.path.join(BASE, "features", "panels", "afri_heatmap.html"), encoding="utf-8") as _f:
    _hm = _f.read()
_hm = _hm.replace(
    'fetch(ENDPOINT+"?exchange="+encodeURIComponent(activeEx))',
    "fetch('../../static_data/heatmap_' + activeEx + '.json')",
)
_hm = _hm.replace(
    'fetch(ENDPOINT + "?exchange=" + encodeURIComponent(activeEx))',
    "fetch('../../static_data/heatmap_' + activeEx + '.json')",
)
# the deployed build reads a snapshot file, not a live feed: the panel must
# not claim "LIVE - polling 15s" over data that only moves when we redeploy.
# Show the snapshot's own asOf date only (no EOD SNAPSHOT wording).
_hm = _hm.replace(
    '''    $("statusTxt").textContent=live?"LIVE - polling "+(POLL_MS/1000)+"s":"SAMPLE";''',
    '''    $("statusTxt").textContent=live?(snapAsOf?"\\u00b7 "+snapAsOf:""):"";''',
)
_hm = _hm.replace(
    '    $("dot").className="dot "+(live?"live":"sample");',
    '    $("dot").className="dot "+(live?"eod":"sample");',
)
# capture the snapshot timestamp off the payload and stop the 15s poll of a
# file that cannot change between deploys
_hm = _hm.replace(
    '  var POLL_MS=15000;',
    '  var POLL_MS=15000, snapAsOf="";',
)
_hm = _hm.replace(
    '        draw(normalize(rows));setStatus(true);',
    '        snapAsOf=(d.asOf||"").slice(0,10);draw(normalize(rows));setStatus(true);',
)
_hm = _hm.replace(
    '  function startPolling(){if(pollTimer)clearInterval(pollTimer);pollTimer=setInterval(load,POLL_MS);}',
    '  function startPolling(){/* static build: the snapshot changes only on deploy, but the first draw can land before the panel has its final width - redraw once layout settles */ setTimeout(load,300); setTimeout(load,1200);}',
)
_hm = _hm.replace(
    '        $("src").textContent="source: /api/heatmap?exchange="+activeEx;',
    '        $("src").textContent="";',
)
_hm = _hm.replace(
    '        $("refreshTxt").textContent="updated "+new Date().toLocaleTimeString();',
    '        $("refreshTxt").textContent=snapAsOf?("data as of "+snapAsOf):"";',
)
# .dot.eod needs a colour of its own (amber = real but not live)
_hm = _hm.replace(".dot.live{", ".dot.eod{background:#e0a341;box-shadow:0 0 6px #e0a341}\n  .dot.live{")

with open(os.path.join(TERM, "features", "panels", "afri_heatmap.html"), "w", encoding="utf-8") as _f:
    _f.write(_hm)
print("  static heatmap: remapped to static_data/heatmap_X.json + drill-down")
shutil.copy(os.path.join(BASE, "static_data", "afri_screener_static.html"),
            os.path.join(TERM, "features", "panels", "afri_screener.html"))
# copy the rest of the panels (static snapshot versions where they exist,
# otherwise originals - they degrade gracefully to SAMPLE data)
STATIC_PANELS = ["afri_bnd.html", "afri_reg.html", "afri_fx.html", "afri_glco.html", "afri_ratings.html", "afri_tas.html", "afri_financials.html", "afri_compare.html", "afri_corp.html", "afri_news.html",
                 "afri_ann.html", "afri_trade.html", "afri_macro.html",
                                              "afri_portfolio.html", "afri_research.html"]
# (all panels now have static snapshot versions; nothing extra to copy)
# static snapshot panels read static_data/*.json
for p in STATIC_PANELS:
    # static_data holds the snapshot variants; features/panels holds the
    # canonical (version-controlled) source. Prefer the snapshot, fall back to
    # the source so a panel that needs no snapshot variant still ships.
    src = os.path.join(BASE, "static_data", p)
    origin = "static"
    if not os.path.exists(src):
        src = os.path.join(BASE, "features", "panels", p)
        origin = "source"
    if os.path.exists(src):
        shutil.copy(src, os.path.join(TERM, "features", "panels", p))
        print(f"  {origin} panel: {p}")
    else:
        print(f"  MISSING panel: {p}")

# static data
shutil.copytree(os.path.join(BASE, "static_data"),
                os.path.join(TERM, "static_data"),
                # the *_pdfs folders are ~148 MB of source documents that
                # nothing on the site links to (ngx_financials.json references
                # them by absolute local path). Shipping them would triple the
                # Pages payload for files no visitor can reach.
                ignore=shutil.ignore_patterns("afri_heatmap_static.html",
                                              "ngx_pdfs", "nse_pdfs", "jse_pdfs",
                                              "financials_all.json",
                                              # 8 MB raw doclib filing index built by the
                                              # NGX archive scripts. Nothing on the site
                                              # requests it; it is a fetch intermediate.
                                              "ngx_filings_raw.json", "ngx_missing_codes.json",
                                              # 8 MB fetch intermediate. The panel reads
                                              # financials/<TKR>__<type>.json and
                                              # financials_index.json; nothing on the site
                                              # ever requests this file.
                                              "yahoo_financials*.json",
                                              # the bot's outputs fed the BOT panel only; with the
                                              # panel gone nothing on the site reads them, and they
                                              # are ~1.1 MB. market_bot.py still writes them locally
                                              # for the mutxri_ai.py commands.
                                              "bot_signals.json", "bot_market_state.json",
                                              "bot_flags.json", "statement_corpus.json",
                                              # Underscore-prefixed files are working notes:
                                              # CEO/logo research dumps, pre-change backups,
                                              # task lists. Nothing on the site fetches any of
                                              # them, and shipping them published ~1.6 MB of
                                              # scratch data to the public site (one dump even
                                              # carried foreign-language search results).
                                              "_*"))

# ================= LANDING PAGE (served at /) =================
# landing/index.html -> root index.html
LANDING = os.path.join(BASE, "landing")
if os.path.isdir(LANDING):
    shutil.copy(os.path.join(LANDING, "index.html"), os.path.join(DEPLOY, "index.html"))
    # screenshots (assets/)
    if os.path.isdir(os.path.join(LANDING, "assets")):
        shutil.copytree(os.path.join(LANDING, "assets"),
                        os.path.join(DEPLOY, "assets"), dirs_exist_ok=True)
    print("  landing page at root + terminal at /terminal/")

# .nojekyll (critical - prevents Jekyll stripping)
open(os.path.join(DEPLOY, ".nojekyll"), "w").write("")

# Google Search Console verification file.
# It lives at the site root and Google re-fetches it to prove ownership, so it
# must survive every rebuild. It was previously only present on the gh-pages
# branch, which meant any rebuild dropped it and un-verified the property.
_gv = "google8ac2c76e6c8ae371.html"
_gv_src = os.path.join(BASE, _gv)
if os.path.exists(_gv_src):
    shutil.copy(_gv_src, os.path.join(DEPLOY, _gv))
    print("  google site verification file kept at the site root")
else:
    print("  WARNING: %s missing - Search Console ownership will break" % _gv)

# README
readme = """# MUTXRI TERMINAL

Market terminal: NSE Nairobi, NGX Lagos, JSE Johannesburg, EGX Cairo.

**Live site: https://mutxriterminal.com/**

This repository holds the static build served by GitHub Pages. Data is a
**snapshot** (EOD listings, heatmaps, indices) captured from the live server -
it does not update in real time.

- Per-security candlestick history: static_data/history/<SYM>.json (JSE/EGX,
  Yahoo EOD 1y daily bars). NGX/NSE have no free historical feed.
- Live endpoints (chart/metrics/quotes) are NOT available in this static build;
  the UI shows an honest notice when clicked.

Data snapshot: {date}
"""
open(os.path.join(DEPLOY, "README.md"), "w", encoding="utf-8").write(
    readme.format(date=__import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M")))

# list result
# 2026-10-10: the two counters below were both wrong, and the tree-size guard
# silently depended on one of them. `sum(len(f) for ... for f in fs)` sums the
# LENGTH OF FILENAMES, and `sum(len(fs) for ... for f in fs)` runs its inner
# loop once per file while adding the directory's whole file count each time,
# so it produced a sum of squares (reported as 42,047,634 files). A guard that
# compares that number against a floor can never fire. Count with os.walk over
# the directories, and size with getsize, so both figures mean what they say.
# --- cache busting ------------------------------------------------------
# GitHub Pages serves every file with Cache-Control: max-age=600, so a browser
# that already has a data file keeps it for ten minutes. On 12 November 2026 a
# holder table naming the wrong people was corrected and published, and the
# correction could not be seen for ten minutes - which for a correction of that
# kind is ten minutes too long, and is indistinguishable from the fix having
# failed.
#
# Every HTML file in the DEPLOY tree therefore gets a small script ahead of its
# own code that stamps each static_data request with this build's id. A new
# build is a new id, so a publish invalidates every data file at once, while
# files that did not change keep their normal caching. The source tree is not
# touched: this is a build step, and the stamp has to differ per build.
_stamp = time.strftime("%Y%m%d%H%M%S")
_buster = (
    "<script>(function(){var V=%r;var f=window.fetch;if(!f||window.__mxv)return;"
    "window.__mxv=V;window.fetch=function(i,o){try{"
    "var u=(typeof i==='string')?i:(i&&i.url);"
    "if(u&&u.indexOf('static_data/')>=0&&u.indexOf('v=')<0){"
    "var s=u+(u.indexOf('?')<0?'?':'&')+'v='+V;"
    "i=(typeof i==='string')?s:new Request(s,i);}"
    "}catch(e){}return f.call(this,i,o);};})();</script>"
    # ---- AND THE PAGE CHECKS ITS OWN AGE ----------------------------------
    # The block above busts the DATA files. It could never bust the page that
    # carries it: the shell is index.html, GitHub Pages serves it with its own
    # caching, and no header can be set on it from here. So a reader who had the
    # terminal open before a publish kept running the old shell for as long as
    # their browser felt like it, saw none of the changes, and was told to press
    # ctrl+shift+R. That is not a fix, it is a thing to remember, and the owner
    # hit it three times in two days with a demo to give.
    #
    # The page now asks the site what the current build is and reloads itself
    # once if it is behind. sessionStorage holds the build it already reloaded
    # for, so a stale answer or a failed publish cannot put it in a loop; any
    # error at all leaves the page exactly as it was.
    "<script>(function(){var V=%r;"
    "try{fetch('/build.json?cb='+Date.now(),{cache:'no-store'})"
    ".then(function(r){return r.ok?r.json():null;})"
    ".then(function(d){"
    "if(!d||!d.build||d.build===V)return;"
    "try{if(sessionStorage.getItem('mxv')===d.build)return;"
    "sessionStorage.setItem('mxv',d.build);}catch(e){return;}"
    "var q=location.search?location.search+'&':'?';"
    "location.replace(location.pathname+q+'v='+d.build+location.hash);"
    "})['catch'](function(){});}catch(e){}})();</script>"
) % (_stamp, _stamp)

_stamped = 0
_scripts = 0
import re as _re
for _root, _dirs, _fs in os.walk(DEPLOY):
    for _f in _fs:
        if not _f.endswith(".html"):
            continue
        _p = os.path.join(_root, _f)
        try:
            _t = io.open(_p, encoding="utf-8").read()
        except Exception:
            continue
        _orig = _t
        if "__mxv" not in _t and "static_data/" in _t:
            _i = _t.lower().find("<head>")
            if _i >= 0:
                _t = _t[:_i + 6] + _buster + _t[_i + 6:]
                # A <script src> and an <img src> never reach window.fetch, so the
                # wrapper above cannot stamp them. They are stamped here instead, in the
                # markup, so a code fix is not held back by a ten minute cache either.
                _t = _re.sub(r'((?:src|href)=")((?:\.\./)*static_data/[^"?]+)(")',
                             lambda m: m.group(1) + m.group(2) + "?v=" + _stamp + m.group(3), _t)
                _stamped += 1
        # The panels' own scripts (_fresh.js in every panel, mx_chart_tools.js,
        # tickerfix.js) sit beside the page, not under static_data, so the rule
        # above never reached them: a fix to _fresh.js itself, the thing that
        # keeps panels off cached data, could be held back by the same cache.
        # Every same-site <script src> without a query string is stamped, on every
        # page, including the two panels (NOTE, VAL) that read no static_data. A
        # src that already carries a query is left alone, so a rerun is a no-op.
        _t2 = _re.sub(r'(<script\b[^>]*\bsrc=")((?!https?:|//|data:)[^"?#]+\.js)(")',
                      lambda m: m.group(1) + m.group(2) + "?v=" + _stamp + m.group(3), _t)
        if _t2 != _t:
            _scripts += 1
            _t = _t2
        if _t != _orig:
            io.open(_p, "w", encoding="utf-8").write(_t)
# The answer to "what is the current build". Written last, at the deploy root,
# so '/build.json' resolves for the landing page and for /terminal/ alike.
io.open(os.path.join(DEPLOY, "build.json"), "w", encoding="utf-8").write(
    chr(123) + chr(34) + "build" + chr(34) + ": " + chr(34) + _stamp + chr(34) + chr(125))
print("cache buster v%s added to %d html files, own scripts stamped in %d, build.json written" % (_stamp, _stamped, _scripts))

total = sum(os.path.getsize(os.path.join(r, f))
            for r, _, fs in os.walk(DEPLOY) for f in fs)
files = sum(len(fs) for _, _, fs in os.walk(DEPLOY))

# 2026-10-10: abort if the assembled tree came out far short of the branch.
# A truncated tree is indistinguishable from a deliberate mass deletion, and that
# is exactly how 4,621 files (the entire history archive) were once deleted: a
# source walk returned early, the tree came out short, and the publish read the
# shortfall as an instruction to remove those files. No published state of this
# repo has been below ~11.5k files, so a tree under the floor means the walk did
# not complete. Failing here costs one run; failing silently costs the data.
MIN_TREE_FILES = 11000
if files < MIN_TREE_FILES:
    print(f"ABORT: assembled tree has {files} files, under the {MIN_TREE_FILES} floor.")
    print("       A short tree means the source walk did not complete.")
    print("       Nothing will be published from this tree.")
    if os.environ.get("FORCE_SMALL_TREE") != "1":
        raise SystemExit(1)
    print("       FORCE_SMALL_TREE=1 is set, continuing anyway.")

print(f"Deploy folder ready: {DEPLOY}")
print(f"  files: {files}, total size: {total/1024:.0f} KB")
for root, dirs, fs in os.walk(DEPLOY):
    for f in fs:
        print(f"  {os.path.relpath(os.path.join(root, f), DEPLOY)}")
