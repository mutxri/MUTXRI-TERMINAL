#!/usr/bin/env python3
"""assemble_deploy.py - build the GitHub Pages deploy folder."""
import io, os, re, shutil, sys, hashlib, time

BASE = os.path.dirname(os.path.abspath(__file__))
DEPLOY = os.path.join(BASE, "gh_pages_deploy2")

# ================= DO NOT BUILD FROM A FILE THAT IS MID-EDIT =============
# This script builds the deploy tree out of the WORKING TREE. Whatever is on
# disk at this instant is what the site will serve, finished or not. The size
# floor below catches a shell truncated to nothing; it cannot catch a rewrite
# that is half done and still a plausible size, which is how landing/index.html
# once went backwards by seven kilobytes.
#
# So: refuse to build while a hand-edited presentation source is still warm.
# MUTXRI_PUBLISH_NOW=1 overrides it, and the two deliberate publishers set it -
# deploy.py because I asked for the deploy and have looked at what I am
# shipping, refresh_all.py because it has just waited for the edits to settle.
# Anything else that builds this tree gets the protection by default.
if os.environ.get("MUTXRI_PUBLISH_NOW") != "1":
    try:
        import publish_hold as _hold
    except Exception as _he:
        print("  WARNING: publish_hold unavailable (%s); building without the "
              "mid-edit guard" % _he)
        _hold = None
    if _hold is not None:
        _reason = _hold.held_by_file()
        if _reason is not None:
            raise SystemExit(
                "REFUSING TO BUILD: .publish_hold is present (%s). Remove it, or set "
                "MUTXRI_PUBLISH_NOW=1 to build anyway." % _reason)
        _warm = _hold.warm()
        if _warm:
            raise SystemExit(
                "REFUSING TO BUILD: %d source file(s) were edited in the last %d "
                "seconds, newest %s at %.0fs ago. Building now would publish a half "
                "finished edit. Wait for them to settle, or set MUTXRI_PUBLISH_NOW=1 "
                "if you know the edit is complete."
                % (len(_warm), _hold.QUIET, _warm[0][0], _warm[0][1]))

# --- shared publish lock ---------------------------------------------------
# This builder WRITES the staging directory that _publish_git.sh COPIES onto
# gh-pages, and refresh_all.py can run the two from independent schedules. With
# no shared lock a build empties the folder a publish is reading (observed
# 2026-10-05: the publish aborted with "a concurrent assemble emptied it"), and
# a build that loses the race can ship a tree with ZERO panel files, so every
# panel 404s and the site's 404 page nests the terminal inside each panel frame.
# Take the SAME _publish.lock the publish uses, WAIT for it rather than failing,
# take it over only when stale by the same 2400 s margin, and release it on
# every exit path (atexit runs for a normal exit, an uncaught exception and
# SystemExit alike). A parent that already holds the lock sets
# MUTXRI_PUBLISH_LOCK_HELD=1 so this build does not deadlock on its own parent.
import publish_lock
publish_lock.hold(label="assemble")


# clean
def _robust_rmtree(path, attempts=30):
    """Windows puts a transient lock on files a scanner or another process is
    reading, so a single rmtree can abort part-way and leave the deploy folder
    half-deleted (PermissionError WinError 32). Retry the whole tree, then
    clear whatever is left file by file, so a rebuild never fails on a lock.

    Returns the number of files it could NOT remove (0 = fully cleared). A
    non-zero return is a leftover that could otherwise ship as a stale file, so
    the caller reports it rather than letting it pass silently.

    It REFUSES the repo's SOURCE static_data tree (via static_data_delete_guard):
    this clean exists to clear the DEPLOY COPY, which is rebuilt from source, and
    a mis-resolved target must never take the source tree - static_data/ is
    gitignored, so a whole-directory delete there has no recovery path.
    """
    import static_data_delete_guard as _sdg
    if _sdg.is_source_static_data(path):
        sys.exit("ABORT: _robust_rmtree() was pointed at the SOURCE static_data tree "
                 "(%s). static_data/ is gitignored and this clean only ever clears "
                 "the deploy copy; refusing." % path)
    import stat as _stat
    import time
    for _ in range(attempts):
        try:
            shutil.rmtree(path)
            return 0
        except PermissionError:
            time.sleep(2)
    for root, dirs, files in os.walk(path, topdown=False):
        for f in files:
            _p = os.path.join(root, f)
            try:
                os.unlink(_p)
            except OSError:
                try:
                    os.chmod(_p, _stat.S_IWRITE)
                    os.unlink(_p)
                except OSError:
                    pass
        for d in dirs:
            try:
                os.rmdir(os.path.join(root, d))
            except OSError:
                pass
    try:
        os.rmdir(path)
    except OSError:
        pass
    if not os.path.exists(path):
        return 0
    return sum(len(fs) for _, _, fs in os.walk(path))

if os.path.exists(DEPLOY):
    _leftover = _robust_rmtree(DEPLOY)
    if _leftover:
        print("  WARNING: %d file(s) under %s were locked and survived the clean. "
              "The build overwrites everything it copies, but a stale file no "
              "longer in the source could ship - check for a process holding it."
              % (_leftover, DEPLOY))
os.makedirs(DEPLOY, exist_ok=True)

# ================= TERMINAL (served at /terminal/) =================
TERM = os.path.join(DEPLOY, "terminal")
os.makedirs(TERM, exist_ok=True)

# index.html (static build) - terminal entry
#
# THE SHELL IS CHECKED BEFORE IT IS COPIED, AND THE BUILD DIES IF IT IS WRONG.
# On 2026-12-06 an edit script opened static_index.html for writing and only
# then hit an encoding error, which left the 690KB terminal shell as an empty
# file. The scheduled refresh assembled it, pushed it, and mutxriterminal.com
# served a blank terminal for five minutes. Nothing in the chain objected: a
# zero byte file copies fine, diffs fine and uploads fine.
#
# A build must not be able to publish a shell that cannot be a shell. The floor
# is absolute AND relative: an absolute size catches truncation to nothing, and
# a comparison against the copy already in the deploy folder catches the subtler
# case where a file is half written. Both raise, because the whole point is that
# this step must never quietly continue.
_shell_src = os.path.join(BASE, "static_index.html")
_shell_dst = os.path.join(TERM, "index.html")
_SHELL_MIN_BYTES = 200_000          # the real file is ~690KB; a sane shell is never this small
_SHELL_MIN_RATIO = 0.60             # against the last shell that shipped

_shell_new = os.path.getsize(_shell_src)
if _shell_new < _SHELL_MIN_BYTES:
    raise SystemExit(
        "REFUSING TO BUILD: static_index.html is %d bytes, below the %d byte floor. "
        "The terminal shell has been truncated or half written; publishing it would "
        "serve a blank terminal. Restore it before building." % (_shell_new, _SHELL_MIN_BYTES))
if os.path.exists(_shell_dst):
    _shell_old = os.path.getsize(_shell_dst)
    if _shell_old and _shell_new < _shell_old * _SHELL_MIN_RATIO:
        raise SystemExit(
            "REFUSING TO BUILD: static_index.html is %d bytes, down from %d in the last "
            "build (%.0f%%). A shell does not lose a third of itself in one edit; this is "
            "a half written file. Restore it before building."
            % (_shell_new, _shell_old, 100.0 * _shell_new / _shell_old))

shutil.copy(_shell_src, _shell_dst)

# tickerfix.js (NaN/404/tape fixes - must ship with the page)
shutil.copy(os.path.join(BASE, "tickerfix.js"), os.path.join(TERM, "tickerfix.js"))
# _fresh.js - the read-stamp every PANEL loads instead of a cached static_data file.
# The panels are documents of their own and do their own fetching, so the shell's
# wrapper never reached them: two FOCUS windows on the same URL answered differently
# because one read a cached board. Each panel loads this with a plain script tag, and
# the assembler copies html but not js, so without this line the tag 404s and the
# stamp silently does nothing.
_fresh_src = os.path.join(BASE, "features", "panels", "_fresh.js")
if os.path.exists(_fresh_src):
    _fresh_dst_dir = os.path.join(TERM, "features", "panels")
    # the panels directory may not exist yet at this point in the build, so it is
    # made rather than assumed: the first attempt died on FileNotFoundError here and
    # left an incomplete deploy tree, which the push then (correctly) refused to
    # publish for deleting 12,883 files
    os.makedirs(_fresh_dst_dir, exist_ok=True)
    shutil.copy(_fresh_src, os.path.join(_fresh_dst_dir, "_fresh.js"))
    print("  features/panels/_fresh.js shipped")

# mx_theme.css - THE HOUSE STYLE. Every panel links it, so a deploy that leaves
# it behind serves 38 panels with no tokens and no chrome: the link 404s and the
# whole terminal falls back to each panel's inline colours. The assembler copies
# html, not css, so this line is the only thing that ships it. If a panel ever
# stops linking it, that is a bug in the panel, not a reason to drop this.
_theme_src = os.path.join(BASE, "features", "panels", "mx_theme.css")
if os.path.exists(_theme_src):
    _theme_dst_dir = os.path.join(TERM, "features", "panels")
    os.makedirs(_theme_dst_dir, exist_ok=True)
    shutil.copy(_theme_src, os.path.join(_theme_dst_dir, "mx_theme.css"))
    print("  features/panels/mx_theme.css shipped (%d bytes)" % os.path.getsize(_theme_src))
else:
    print("  WARNING: features/panels/mx_theme.css is MISSING - panels will ship unstyled")

# custom domain declaration for GitHub Pages
with open(os.path.join(DEPLOY, "CNAME"), "w", encoding="utf-8") as _c:
    _c.write("mutxriterminal.com\n")

# documentation page (root-level, linked from landing)
shutil.copy(os.path.join(BASE, "docs.html"), os.path.join(DEPLOY, "docs.html"))

# data methodology page (root-level). It lived in the source tree and is linked
# from llms.txt and the docs nav, but was never copied here, so every link to it
# served a 404. Ship it.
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
        # app.mutxriterminal.com/X is served from /terminal/X, so the shell's
        # root-relative /mutxri_logo.svg is a 404 there unless the files sit in
        # terminal/ too. Without this the app's tab shows the browser's globe.
        shutil.copy(_src, os.path.join(TERM, _logo))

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
with open(os.path.join(BASE, "features", "panels", "mx_heatmap.html"), encoding="utf-8") as _f:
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
_hm = _hm.replace(".dot.live{", ".dot.eod{background:#e0a340;box-shadow:0 0 6px #e0a340}\n  .dot.live{")

with open(os.path.join(TERM, "features", "panels", "mx_heatmap.html"), "w", encoding="utf-8") as _f:
    _f.write(_hm)
print("  static heatmap: remapped to static_data/heatmap_X.json + drill-down")
# 2026-10-13: the screener used to be shipped by copying a hand-built
# static_data/mx_screener_static.html dated 2026-10-09 over the panel. That copy
# was OBSOLETE and harmful: its STATIC_MODE fetch pointed at /api/screener_<EX>.json
# (wrong path) while the live features/panels/mx_screener.html already fetches
# ../../static_data/screener_<EX>.json correctly - so every edit to the screener
# was silently overwritten at build time and never reached the site. The screener
# now ships from features/panels through the STATIC_PANELS loop like every other
# panel (it is listed there), and no static_data copy can shadow it.
# ---------------------------------------------------------------------------
# PANELS: features/panels is the SINGLE SOURCE OF TRUTH. A static_data/<panel>.html
# mirror is NEVER shipped, even when one exists.
#
# WHY (2026-10-06). This loop used to copy static_data/<panel>.html IN PREFERENCE
# to features/panels/<panel>.html. static_data/ is gitignored, is not the file any
# agent edits, and its panel copies had drifted. Nine panels had such a mirror
# (bnd corp financials fx glco news ratings reg tas), so an edit to
# features/panels reached NOTHING for them: the build shipped mx_fx.html at
# 8518 bytes (a mirror that still carried SAMPLE_USD_RATES) while the real,
# version-controlled source on disk was 9325 bytes and reads the actual
# static_data/fx.json. The owner saw the old screen and said "no changes here".
#
# WHY IT CANNOT REGRESS. The shadowing is REMOVED, not re-ordered: for a panel
# name there is now exactly ONE candidate source (features/panels), so no second
# file can ever win. Every one of the nine features/panels panels already fetches
# its static_data/*.json fallback with the correct relative path
# (`../../static_data/...`), so nothing depends on the mirror, and no served page
# links to static_data/<panel>.html (verified). The stale mirrors are quarantined
# out of static_data into static_data/_stale_panels/ - an `_*` name the static_data
# copier below already excludes from the deploy - so a future edit cannot pick one
# up by accident. Finally the build byte-verifies every shipped panel against its
# source and ABORTS on any mismatch, and PRINTS every panel where the ignored
# mirror differed from the shipped source, so a silent stale ship becomes a line
# in the build log instead of the old screen on the live site.
# ---------------------------------------------------------------------------
PANELS_SRC = os.path.join(BASE, "features", "panels")
# THE PANEL LIST IS NOT WRITTEN BY HAND ANY MORE (2026-11-12).
# It used to be, and it drifted: eight panels the app registers - AL, EM, GR,
# HP, MOST, NOTE, QM and SECF - were never added to it, so typing their name
# opened a window onto a 404 for every reader, on the live site, for as long as
# they had existed. The shell's own registry is the only list that can be right,
# so it is read from static_index.html and anything the registry names but the
# source tree lacks stops the build.
_REGISTRY = os.path.join(BASE, "static_index.html")
_PANEL_RE = re.compile(r"url:\s*'features/panels/(mx_[a-z0-9_]+\.html)'")
try:
    _registered = sorted(set(_PANEL_RE.findall(io.open(_REGISTRY, encoding="utf-8").read())))
except Exception as _re_err:
    print("  WARNING: could not read the panel registry (%s)" % _re_err)
    _registered = []

# a few panels ship without being registered: they are reached from inside
# another panel rather than by typing a name
_EXTRA_PANELS = ["mx_ratings.html", "mx_holders.html", "mx_research.html", "mx_bot.html"]
STATIC_PANELS = sorted(set(_registered) | set(_EXTRA_PANELS))
print("  panels to ship: %d registered + %d reached from elsewhere = %d"
      % (len(_registered), len(set(_EXTRA_PANELS) - set(_registered)), len(STATIC_PANELS)))

_absent = [p for p in _registered if not os.path.exists(os.path.join(PANELS_SRC, p))]
if _absent:
    print("  ABORT: the shell registers panels that do not exist in features/panels:")
    for _p in _absent:
        print("         %s" % _p)
    raise SystemExit(1)


def _sha1(path):
    with open(path, "rb") as _fh:
        return hashlib.sha1(_fh.read()).digest()


# 1. REPORT the stale-ship BEFORE touching anything: every panel whose old
#    static_data mirror differed from the features/panels source now shipped.
_shadowed = []
for p in STATIC_PANELS:
    _stale = os.path.join(BASE, "static_data", p)
    _src = os.path.join(PANELS_SRC, p)
    if os.path.exists(_stale) and os.path.exists(_src) and _sha1(_stale) != _sha1(_src):
        _shadowed.append((p, os.path.getsize(_stale), os.path.getsize(_src)))
if _shadowed:
    print("  STALE static_data PANEL MIRRORS IGNORED (shipping features/panels source):")
    for p, _sb, _fb in _shadowed:
        print("    %s: ignored static_data/%s (%d bytes) -> ship features/panels/%s (%d bytes)"
              % (p, p, _sb, p, _fb))
else:
    print("  no stale static_data panel mirrors to shadow features/panels")

# 2. QUARANTINE the mirrors so they can never shadow features/panels again.
_qdir = os.path.join(BASE, "static_data", "_stale_panels")
for p in STATIC_PANELS:
    _stale = os.path.join(BASE, "static_data", p)
    if os.path.exists(_stale):
        os.makedirs(_qdir, exist_ok=True)
        try:
            shutil.move(_stale, os.path.join(_qdir, p))
            print("  quarantined stale static_data/%s -> static_data/_stale_panels/%s" % (p, p))
        except OSError as _qe:
            print("  WARNING: could not quarantine static_data/%s: %s" % (p, _qe))

# 3. SHIP from features/panels only.
_shipped_from = {}
for p in STATIC_PANELS:
    _src = os.path.join(PANELS_SRC, p)
    if not os.path.exists(_src):
        print("  MISSING panel: %s (features/panels/%s does not exist)" % (p, p))
        continue
    shutil.copy(_src, os.path.join(TERM, "features", "panels", p))
    _shipped_from[p] = _src
    print("  source panel: %s" % p)

# 4. VERIFY every shipped panel is byte-identical to its source. With a single
#    candidate source this can only fail on a copy error - which is exactly the
#    silent-stale-ship case that must never reach the branch.
_mismatch = [p for p, _src in _shipped_from.items()
             if _sha1(_src) != _sha1(os.path.join(TERM, "features", "panels", p))]
if _mismatch:
    raise SystemExit(
        "ABORT: shipped panel(s) do not match their features/panels source: %s"
        % ", ".join(sorted(_mismatch)))
print("  verified: %d shipped panels byte-match features/panels" % len(_shipped_from))

# A terminal with no panel files ships a shell whose every panel frame 404s, and
# (before 2026-10-04) the 404 page redirected that 404 straight back to the
# terminal, nesting the whole shell inside its own panel. Never publish that: if
# not one panel file reached the deploy, stop here.
_panels_dir = os.path.join(TERM, "features", "panels")
_panel_files = [f for f in os.listdir(_panels_dir) if f.endswith(".html")]
if not _panel_files:
    raise SystemExit(
        "ABORT: no panel files in %s - refusing to build a terminal whose "
        "panel frames would all 404" % _panels_dir)
print("  panels in deploy: %d" % len(_panel_files))

# GLOBE: the God's Eye View build, a static bundle shipped beside the panels and
# framed by mx_globe.html at ../../globe/. It is built from its own source and is
# not regenerated here, so the tree is copied verbatim; if it is absent the panel
# says so at run time and the rest of the site is unaffected.
_globe_src = os.path.join(BASE, "globe")
_globe_dst = os.path.join(TERM, "globe")
if os.path.isdir(_globe_src):
    if os.path.exists(_globe_dst):
        _robust_rmtree(_globe_dst)
    shutil.copytree(_globe_src, _globe_dst, dirs_exist_ok=True)
    _gf = 0
    _gb = 0
    for _r, _d, _fs in os.walk(_globe_dst):
        for _f in _fs:
            _gf += 1
            try:
                _gb += os.path.getsize(os.path.join(_r, _f))
            except OSError:
                pass
    print("  globe in deploy: %d files, %.1f MB" % (_gf, _gb / 1048576.0))
    if not os.path.exists(os.path.join(_globe_dst, "index.html")):
        print("  WARNING: globe/index.html is missing; the GLOBE panel will show its empty state")
else:
    print("  globe: not built (no globe/ directory) - GLOBE panel will show its empty state")

# static data
# Clear the destination first: a leftover terminal/static_data (e.g. a file the
# pre-build clean could not remove because it was locked) makes a bare
# shutil.copytree abort with FileExistsError and kills the whole build. Empty it
# robustly, then copy - dirs_exist_ok so a single stubborn path cannot abort.
_sd_dst = os.path.join(TERM, "static_data")
if os.path.exists(_sd_dst):
    _robust_rmtree(_sd_dst)
shutil.copytree(os.path.join(BASE, "static_data"),
                _sd_dst,
                dirs_exist_ok=True,
                # the *_pdfs folders are ~148 MB of source documents that
                # nothing on the site links to (ngx_financials.json references
                # them by absolute local path). Shipping them would triple the
                # Pages payload for files no visitor can reach.
                ignore=shutil.# BOT panel data ships: mx_bot.html is registered in PANELS and served,
# so its three files must reach static_data or the panel renders empty.
ignore_patterns("mx_heatmap_static.html",
                                              "ngx_pdfs", "nse_pdfs", "jse_pdfs",
                                              # 84 MB of NGX source annual reports fetched by
                                              # fetch_ngx_history.py / ngx_collect.py. Nothing on
                                              # the site links to them; they were shipping because
                                              # the folder was added after the ignore list above.
                                              "ngx_pdfs_fresh",
                                              "financials_all.json",
                                              # 26 MB, 5,295 pre-change statement backups left in
                                              # static_data by a 2026-11-15 collector run. They shipped
                                              # and were publicly readable; nothing on the site reads
                                              # them. Keep backups local, never in the deploy set.
                                              "financials_bak*",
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
                                              # for the mutxri_ai.py commands. "statement_corpus.json",
                                              # Underscore-prefixed files are working notes:
                                              # CEO/logo research dumps, pre-change backups,
                                              # task lists. Nothing on the site fetches any of
                                              # them, and shipping them published ~1.6 MB of
                                              # scratch data to the public site (one dump even
                                              # carried foreign-language search results).
                                              "_*", "*.bak_*", "*.bak_before_merge", "*.bak_names", "*_bak_*", "*_pre_mitr*", "*_backup_*"))

# ================= LANDING PAGE (served at /) =================
# landing/index.html -> root index.html
LANDING = os.path.join(BASE, "landing")
if os.path.isdir(LANDING):
    shutil.copy(os.path.join(LANDING, "index.html"), os.path.join(DEPLOY, "index.html"))
    # Every other page in landing/ ships to the root as well. Without this,
    # preview.html (the display-only terminal the landing embeds) is missing
    # from the deploy, its URL 404s, and the site 404 is the landing itself -
    # so the frame rendered the entire landing page inside itself.
    for _extra in sorted(os.listdir(LANDING)):
        _low = _extra.lower()
        if not _low.endswith(".html") or _low == "index.html":
            continue
        if ("backup" in _low or _low.startswith("index_")
                or _low.startswith("_") or ".bak" in _low
                or "_bak_" in _low):
            continue
        shutil.copy(os.path.join(LANDING, _extra), os.path.join(DEPLOY, _extra))
        print("  landing page shipped at root: " + _extra)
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
    #
    # TOP DOCUMENT ONLY. This block is injected into EVERY page that reads
    # static_data, and a panel is a page, so each of the six or so panel iframes
    # the shell opens on load fired its own build.json poll: eight of them were
    # counted on one load of the live site. A panel reloading ITSELF on a build
    # change achieves nothing the shell's own reload does not, because the shell
    # re-creates its panels when it reloads. So the check runs only in the top
    # document. A panel opened on its own in a tab is a top document and still
    # checks, which is the case that actually needs it.
    "<script>(function(){var V=%r;"
    "try{if(window.top!==window.self)return;}catch(e){}"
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
_bjson = chr(123) + chr(34) + "build" + chr(34) + ": " + chr(34) + _stamp + chr(34) + chr(125)
io.open(os.path.join(DEPLOY, "build.json"), "w", encoding="utf-8").write(_bjson)
# MIRRORED UNDER terminal/ ON PURPOSE. The app subdomain is served by a
# Cloudflare worker that tries the /terminal/ prefix FIRST and only falls back
# to the root on a 404, so app.mutxriterminal.com/build.json resolves here when
# this file exists. It must therefore carry the SAME stamp, in the same shape:
# a stale or differently typed copy here is read in preference to the root one,
# and the reload check never settles. (2026-12-16: a copy written as an integer
# put the live site into a reload loop.)
_bterm = os.path.join(DEPLOY, "terminal")
if os.path.isdir(_bterm):
    io.open(os.path.join(_bterm, "build.json"), "w", encoding="utf-8").write(_bjson)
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
