#!/usr/bin/env python3
"""tv_backfill_history.py - EGX price history from TradingView where Yahoo stopped.

The EGX archive is a Yahoo top-up (refresh_history.py). When Yahoo stops serving
a symbol, every later refresh keeps the last bar it had and the board shows that
close as if it were current. On 2026-12-01 eighteen EGX stocks were stuck: KORRA
on its 4 October close of 6.85 (exchange close 1.88; a bonus issue had re-based
the price since), and seventeen more on 22 October, all still trading.

For every EGX history file whose newest bar is more than SESSIONS_BEHIND days
behind the board's session, this fetches the daily series from TradingView
(tv_history.fetch_symbol_deep, the same fetcher the repo uses for backfills,
symbol from _egx_isin_to_ticker.json) and:

  * when TradingView's close on the stored file's LAST day agrees with the stored
    close within 10 per cent (a dividend adjustment at most), appends TradingView's later bars (nothing was
    re-based, so the two series join);
  * when they disagree, the price has been re-based (split, bonus issue) and the
    stored bars are on the old basis, so the file takes TradingView's adjusted
    series whole, as long as it reaches back at least as far as the stored file
    or covers 60 sessions.

The stored file keeps a note of what was done and when. Nothing is written for a
stock TradingView has no newer session for. Usage: python tv_backfill_history.py [--dry] [TICKER ...]
"""
import datetime, json, os, shutil, sys, time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import tv_history as T  # noqa: E402

SD = os.path.join(BASE, "static_data")
HIST = os.path.join(SD, "history")
SESSIONS_BEHIND = 4
DRY = "--dry" in sys.argv
ONLY = {a.upper() for a in sys.argv[1:] if not a.startswith("--")}


def tv_code(row, isin_map):
    isin = str(row.get("sym") or "").split(".")[0]
    v = isin_map.get(isin)
    if v:
        return v.get("ticker") if isinstance(v, dict) else v
    return str(row.get("ticker") or "")


def clean(b):
    out = {"t": b["t"]}
    for k in ("o", "h", "l", "c"):
        if b.get(k) is not None:
            out[k] = round(float(b[k]), 4)
    if b.get("v") is not None:
        out["v"] = float(round(b["v"]))
    return out


def main():
    m = json.load(open(os.path.join(SD, "market_EGX.json"), encoding="utf-8"))
    board = datetime.date.fromisoformat(str(m.get("asOf"))[:10])
    isin_map = json.load(open(os.path.join(SD, "_egx_isin_to_ticker.json"), encoding="utf-8"))
    done = []
    for r in m.get("stocks") or []:
        if ONLY and str(r.get("ticker")).upper() not in ONLY:
            continue
        key = str(r.get("sym") or "")
        p = os.path.join(HIST, key + ".json")
        if not os.path.exists(p):
            continue
        h = json.load(open(p, encoding="utf-8"))
        bars = h.get("bars") or []
        if not bars:
            continue
        last = datetime.date.fromisoformat(str(bars[-1]["t"])[:10])
        if (board - last).days <= SESSIONS_BEHIND and not ONLY:
            continue
        code = tv_code(r, isin_map)
        tv, err = [], None
        for attempt in range(3):
            try:
                tv, err = T.fetch_symbol_deep(lambda: T.TVSession(), "EGX", code)
                break
            except Exception as e:       # a dropped TLS handshake opening the session
                tv, err = [], "%s: %s" % (type(e).__name__, str(e)[:60])
                time.sleep(3 * (attempt + 1))
        time.sleep(1)
        if err or not tv or str(tv[-1]["t"])[:10] <= str(bars[-1]["t"])[:10]:
            print("  %-8s no newer TradingView session (%s)" % (r.get("ticker"), err or (tv[-1]["t"] if tv else "no bars")))
            continue
        tvby = {b["t"]: b for b in tv}
        lastday = str(bars[-1]["t"])[:10]
        same = tvby.get(lastday)
        # within 10%: no split or bonus issue, only TradingView's own adjustment of past
        # bars for a dividend; the stored series is deliberately NOT dividend-adjusted,
        # so the newer sessions are appended rather than the history re-based
        if same and bars[-1].get("c") and abs(same["c"] / bars[-1]["c"] - 1) <= 0.10:
            new = bars + [clean(b) for b in tv if str(b["t"])[:10] > lastday]
            how = "appended %d TradingView sessions after %s" % (len(new) - len(bars), lastday)
        else:
            reaches = str(tv[0]["t"])[:10] <= str(bars[0]["t"])[:10] or len(tv) >= 60
            if not reaches:
                print("  %-8s re-based but TradingView's series is too short (%d bars) to replace the file" % (r.get("ticker"), len(tv)))
                continue
            ratio = (same["c"] / bars[-1]["c"]) if (same and bars[-1].get("c")) else None
            new = [clean(b) for b in tv]
            how = ("replaced with TradingView's adjusted series: the price was re-based after %s "
                   "(TradingView %s vs stored %s on that day%s)" % (
                       lastday, same["c"] if same else "n/a", bars[-1].get("c"),
                       ", factor %.4f" % ratio if ratio else ""))
        print("  %-8s %s -> %s  %s" % (r.get("ticker"), lastday, new[-1]["t"], how))
        done.append(r.get("ticker"))
        if DRY:
            continue
        shutil.copy(p, p + ".bak_tvbackfill_%s" % time.strftime("%Y%m%d"))
        h["bars"] = new
        h["source"] = "Yahoo Finance chart API, then TradingView (EGX:%s) from %s" % (code, lastday)
        h.setdefault("notes", []).append("%s tv_backfill_history.py: %s" % (time.strftime("%Y-%m-%d"), how))
        json.dump(h, open(p, "w", encoding="utf-8"), ensure_ascii=False)
    print("tv_backfill_history: %d EGX histories brought up to date%s" % (len(done), " (dry run)" if DRY else ""))


if __name__ == "__main__":
    main()
