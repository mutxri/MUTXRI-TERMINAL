#!/usr/bin/env python3
"""capture_panel_shots.py - landing stills of the REAL panels, from the terminal.

WHY THIS EXISTS AND capture_landing_shots.py DOES NOT DO IT.
That script shoots preview.html?view=<name>. Those views are a separate, simpler
rendering written for the preview: view=info draws a COMPANY PROFILE table of
name/ticker/exchange/sector rows, where the terminal's MARKET panel draws the
security sheet - the logo, the price, the chart, the counterparty columns, the
statistics band. A visitor who compared the landing page with the product was
looking at two different things, and the owner said so (2026-11-27: "this is not
how the panel looks in the terminal you used the wrong ones").

So this opens the TERMINAL, opens each panel in it the way a reader does, and
photographs that element. What the page shows is then the product by
construction: if a panel changes, the next run of this shows the change.

Shot against the LOCAL build, never the live site. The sign-in gate is removed
in the recording browser only; nothing is typed into it and no account is used.

usage: python capture_panel_shots.py [base-url]
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8778").rstrip("/")
OUT = os.path.join(HERE, "landing", "assets", "shots")

# The landing slots are 1.60 landscape. Shooting at the slot's own shape and
# twice its density is what keeps the terminal's small mono type readable; see
# the note in capture_landing_shots.py about shooting wider and losing it.
SHOT_W, SHOT_H, DSF = 956, 596, 2

# id -> (what to open, how). "rail" targets one of the shell's own columns;
# "panel" opens a panel window and photographs the window, chrome and all,
# which is exactly what a reader sees.
TARGETS = [
    # THE QM SLOT HAD NO SHOT OF QM IN IT. The landing page's first feature is
    # captioned "Every security, one screen" and promises "real prices with
    # per-exchange currencies ... logos to the left of every price", and it was
    # illustrated with the WATCHLIST, which by the owner's own instruction
    # carries NO PRICE on a row. So the one picture meant to prove the claim
    # was the single panel that cannot show it. QM is the quote monitor: the
    # whole board with last, change and volume against every ticker.
    ("qm",          "panel", "qm",         "NSE", ""),
    ("watchlist",   "rail",  "colWatch",   "NSE", ""),
    ("info",        "rail",  "colInfo",    "NSE", "SCOM"),
    ("chart",       "panel", "chart",      "NSE", "SCOM"),
    ("financials",  "panel", "financials", "JSE", "PPH"),
    ("screener",    "panel", "screener",   "NGX", ""),
    # CORPORATE ACTIONS ARE IN ANNOUNCEMENTS, NOT IN CORP. The slot is
    # captioned "dated corporate actions with the action type", and that is
    # exactly the ANNOUNCEMENTS panel's dividend calendar: declaration, book
    # closure and payment, each with its date. CORP is a market overview of
    # gainers, losers and movers, which is a different thing wearing the
    # slot's name.
    ("corpactions", "panel", "ann",        "NSE", ""),
    ("news",        "panel", "news",       "NSE", ""),
    ("trade",       "panel", "trade",      "JSE", "ABG"),
]


def main():
    sys.path.insert(0, HERE)
    import make_social_video as msv
    from playwright.sync_api import sync_playwright

    os.makedirs(OUT, exist_ok=True)
    made, thin = [], []
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, args=[
            "--hide-scrollbars", "--disable-gpu", "--no-sandbox",
            "--force-color-profile=srgb"])
        for sid, kind, target, ex, sym in TARGETS:
            # The workspace has to be wider than the shot: a panel window is
            # placed inside it, and below 821px the shell locks into its mobile
            # stack and the window layer is not drawn at all.
            ctx = b.new_context(viewport={"width": 1500, "height": 950},
                                device_scale_factor=DSF)
            ctx.add_init_script(msv.UNGATE)
            p = ctx.new_page()
            url = "%s/terminal/index.html?ex=%s%s" % (BASE, ex, ("&sym=" + sym) if sym else "")
            try:
                p.goto(url, wait_until="load", timeout=90000)
            except Exception as exc:
                print("  %-12s load failed: %s" % (sid, str(exc)[:60]))
                ctx.close()
                continue
            p.wait_for_timeout(9000)

            # CLEAR THE DESK FIRST. A panel window is absolutely positioned over
            # the rails, so photographing a rail caught whatever happened to be
            # floating above it: the COMPANY INFO shot went out with a FOCUS
            # window and the chat room sitting on top of the sheet. Everything is
            # closed here, and only the one thing being photographed is opened
            # again below.
            p.evaluate("""
                ([kind, target]) => {
                  const M = window.MTPanelWins;
                  if (M) {
                    let open = [];
                    try { open = (M.openIds && M.openIds()) || []; } catch (e) {}
                    open.forEach(k => { try { M.close(k); } catch (e) {} });
                  }
                  const W = window.MTWin;
                  if (W && W.set) {
                    // a rail is photographed on its own, so its neighbours go too
                    const keep = (kind === 'rail')
                      ? ({ colWatch: 'watch', colInfo: 'info', colChat: 'chat', colCenter: 'center' })[target]
                      : null;
                    ['watch', 'center', 'info', 'chat'].forEach(k => {
                      try { W.set(k, kind === 'rail' ? (k === keep) : (k === 'center')); } catch (e) {}
                    });
                  }
                }
            """, [kind, target])
            p.wait_for_timeout(2500)

            if sym:
                p.evaluate("s => { try { openStock(s); } catch (e) {} }", sym)
                p.wait_for_timeout(7000)

            if kind == "rail":
                sel = "#" + target
                # THE WATCHLIST OPENS ON MY LIST, WHICH IS EMPTY ON A FRESH BROWSER.
                # A landing shot reading "Your watchlist is empty" sells nothing and is
                # not what the panel holds for a reader who has used it, so the board is
                # switched to ALL for the photograph.
                if target == "colWatch":
                    p.evaluate("() => { try { if (window.MTWatch) window.MTWatch.setMode('all'); } catch (e) {} "
                               "const b = [...document.querySelectorAll('#colWatch button')]"
                               ".find(x => /^ALL$/i.test((x.textContent || '').trim()));"
                               "if (b) b.click(); }")
                    p.wait_for_timeout(4000)
                p.evaluate("""([sel, w, h]) => {
                    const e = document.querySelector(sel);
                    if (!e) return;
                    e.style.flex = '0 0 ' + w + 'px';
                    e.style.width = w + 'px';
                    e.style.maxWidth = w + 'px';
                    e.style.height = h + 'px';
                    e.style.maxHeight = h + 'px';
                }""", [sel, SHOT_W, SHOT_H])
            else:
                p.evaluate("""([id, w, h]) => {
                    const M = window.MTPanelWins;
                    if (!M) return;
                    try { M.open(id); } catch (e) {}
                    try { M.placeGeometry(id, {x: 10, y: 10, w: w, h: h}); } catch (e) {}
                }""", [target, SHOT_W, SHOT_H])
                sel = '.pwin[data-panelwin="%s"]' % target
            p.wait_for_timeout(9000)

            el = p.query_selector(sel)
            if el is None:
                print("  %-12s %s never appeared" % (sid, sel))
                ctx.close()
                continue
            ink = (el.inner_text() or "").strip()
            dest = os.path.join(OUT, "%s.png" % sid)
            el.screenshot(path=dest, type="png")
            kb = os.path.getsize(dest) / 1024
            print("  %-12s %-34s %6.0f KB  %5d chars  %s"
                  % (sid, sel[:34], kb, len(ink),
                     " ".join(ink.split())[:38]))
            made.append(sid)
            if len(ink) < 120:
                thin.append(sid)
            ctx.close()
        b.close()

    print("\n  %d shots in %s" % (len(made), OUT))
    if thin:
        print("  LOOK AT THESE - almost no text rendered: " + ", ".join(thin))
    return 0


if __name__ == "__main__":
    sys.exit(main())
